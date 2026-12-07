"""Verify the same contracts served by uvicorn, using an isolated registry and queue."""

from contextlib import closing
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from app import joint_review
from app.dispatch_feature import (
    Delivery,
    Lease,
    Receipt,
    acknowledge,
    claim,
    enqueue,
    jobs,
)
from app.intake_fields import PAYLOADS
from app.seed import SEED_ROWS
from app.store import store
from fastapi import HTTPException
from pydantic import ValidationError


class DispatchTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            patch.dict(os.environ, {"DISPATCH_DB": str(Path(temp) / "deliveries.db")})
        )

    def test_acknowledgement_and_replay(self):
        delivery = Delivery(reference="example", message="检查回执")
        original = enqueue(delivery)
        lease = claim(Lease(worker="one"))
        self.assertEqual(lease["id"], original["id"])
        with self.assertRaises(HTTPException) as error:
            acknowledge(original["id"], Receipt(token="stale"))
        self.assertEqual(error.exception.status_code, 409)
        acknowledge(original["id"], Receipt(token=lease["token"]))
        self.assertEqual(enqueue(delivery)["state"], "已完成")
        self.assertEqual(len(jobs()), 1)

    def test_field_contracts_match_openapi(self):
        for key, model in PAYLOADS.items():
            with self.subTest(key=key):
                schema = model.model_json_schema()
                values = {field: "记录" for field in schema["required"]}
                self.assertEqual(
                    model(**values).model_dump(by_alias=True, exclude_none=True), values
                )
                with self.assertRaises(ValidationError):
                    model(**(values | {"未知字段": "无效"}))
                with self.assertRaises(ValidationError):
                    model()


class JointReviewTests(unittest.TestCase):
    """联审证据包：按轮签发、重试、签收、补充轮次与提交凭据。"""

    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(temp) / "workbench.sqlite3"
        self.enterContext(patch.object(store, "path", self.path))
        with closing(store.connect()) as db, db:
            db.execute("CREATE TABLE modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)")
            db.executemany(
                "INSERT INTO modules VALUES (?,?)",
                [(name, json.dumps(rows, ensure_ascii=False)) for name, rows in SEED_ROWS.items()],
            )

    def issue(self, plan_id=1, auditor="审核员甲", recipient="外勤乙", round_no=None):
        return joint_review.apply_for_package(
            joint_review.ApplicationRequest(
                plan_id=plan_id, auditor=auditor, recipient=recipient, round=round_no
            )
        )

    def withdraw(self, module, entry_id):
        with store.edit(module):
            row = next(r for r in store.rows(module) if r["id"] == entry_id)
            row["status"] = "已撤回"

    def test_package_has_plan_and_confirmed_evidence_same_round(self):
        status, body = self.issue()
        self.assertEqual(status, 201)
        download = body["download"]
        self.assertEqual(download["round"], 1)
        self.assertEqual(download["issued_to"], {"auditor": "审核员甲", "recipient": "外勤乙"})
        modules = {item["module"] for item in download["materials"]}
        self.assertEqual(modules, {"equip_audit", "safety"})

        response = joint_review.download_file(download["download_no"])
        archive = zipfile.ZipFile(io.BytesIO(response.body))
        self.assertEqual(
            archive.namelist(), ["manifest.json", "签发说明.txt", "plan.csv", "equip_audit.csv", "safety.csv"]
        )
        manifest = json.loads(archive.read("manifest.json"))
        self.assertEqual(manifest["plan"], download["plan"])
        self.assertEqual(manifest["round"], 1)
        # 包内证据与签发说明逐条同摘要
        self.assertEqual(
            {item["digest"] for item in download["materials"]},
            {item["digest"] for item in manifest["evidence"]["safety"] + manifest["evidence"]["equip_audit"]},
        )

    def test_retry_same_download_no_and_interrupted_reissue(self):
        _, body = self.issue()
        download_no = body["download"]["download_no"]
        status, statement = joint_review.download_statement(download_no)
        self.assertEqual(status, 200)
        self.assertEqual(statement["statement"]["issued_to"]["recipient"], "外勤乙")
        self.assertEqual(len(statement["statement"]["materials"]), len(body["download"]["materials"]))
        self.assertEqual(
            statement["statement"]["file_sha256"], body["download"]["file_sha256"]
        )
        # 同一受理重试：沿用原下载编号，不另发新包
        status, retried = self.issue()
        self.assertEqual(status, 201)
        self.assertTrue(retried["reused"])
        self.assertEqual(retried["download"]["download_no"], download_no)
        self.assertEqual(joint_review.list_downloads(plan_id=1)["total"], 1)

    def test_missing_evidence_reported_and_application_retained(self):
        status, body = self.issue(plan_id=4)
        self.assertEqual(status, 422)
        self.assertFalse(body["ok"])
        self.assertEqual(body["status"], "未签发")
        self.assertEqual(len(body["missing"]), 2)
        self.assertTrue(any("设备验收" in item for item in body["missing"]))
        self.assertTrue(any("安全材料" in item for item in body["missing"]))
        application_no = body["application"]["application_no"]
        self.assertIn("缺少必需依据", body["message"])

        # 原先保留的未签发申请仍可查明
        status, detail = joint_review.application_detail(application_no)
        self.assertEqual(status, 200)
        self.assertEqual(detail["application"]["status"], "未签发")
        self.assertNotIn("statement", detail)

        # 依据仍未补齐时，重新核验继续保留
        status, again = joint_review.issue_retained(application_no)
        self.assertEqual(status, 422)
        self.assertFalse(again["ok"])

    def test_retained_application_issues_after_evidence(self):
        _, missing = self.issue(plan_id=4)
        self.assertEqual(missing["status"], "未签发")
        with store.edit("equip_audit"):
            row = next(r for r in store.rows("equip_audit") if r["id"] == 4)
            row["status"] = "已确认"
        with store.edit("safety"):
            row = next(r for r in store.rows("safety") if r["id"] == 4)
            row["status"] = "已确认"
        status, issued = joint_review.issue_retained(missing["application"]["application_no"])
        self.assertEqual(status, 201)
        self.assertEqual(issued["download"]["round"], 1)

    def test_supplement_round_does_not_overwrite_old_package(self):
        _, first = self.issue()
        old_no = first["download"]["download_no"]
        old_materials = {item["id"] for item in first["download"]["materials"] if item["module"] == "safety"}
        self.assertIn(5, old_materials)

        self.withdraw("safety", 5)
        status, second = self.issue()
        self.assertEqual(status, 201)
        self.assertEqual(second["download"]["round"], 2)
        self.assertNotIn(5, {item["id"] for item in second["download"]["materials"] if item["module"] == "safety"})

        status, old_statement = joint_review.download_statement(old_no)
        self.assertEqual(status, 200)
        self.assertIn(5, {item["id"] for item in old_statement["statement"]["materials"] if item["module"] == "safety"})
        self.assertEqual(old_statement["statement"]["superseded_by"], second["download"]["download_no"])
        self.assertFalse(old_statement["statement"]["current"])

    def test_receipt_must_match_round_and_digest(self):
        _, first = self.issue()
        download_no = first["download"]["download_no"]
        status, wrong = joint_review.add_receipt(
            download_no, joint_review.ReceiptRequest(recipient="外勤乙", round=2)
        )
        self.assertEqual(status, 409)
        status, wrong = joint_review.add_receipt(
            download_no, joint_review.ReceiptRequest(recipient="外勤乙", material_digest="bad")
        )
        self.assertEqual(status, 409)
        status, good = joint_review.add_receipt(
            download_no,
            joint_review.ReceiptRequest(
                recipient="外勤乙", round=1, material_digest=first["download"]["basis_digest"],
                safety_receipt="SAFE-RCPT-1",
            ),
        )
        self.assertEqual(status, 201)
        self.assertTrue(good["round_match"])
        self.assertEqual(good["receipt"]["round"], 1)

    def test_credential_identifies_version_and_excludes_supplement(self):
        _, first = self.issue()
        self.withdraw("safety", 5)
        _, second = self.issue()

        status, old = joint_review.submit_review(
            joint_review.SubmissionRequest(credential=first["credential"], submitted_by="安全员丙")
        )
        self.assertEqual(status, 201)
        self.assertEqual(old["material_version"]["round"], 1)
        self.assertEqual(
            old["material_version"]["download_no"], first["download"]["download_no"]
        )
        self.assertIn(second["download"]["download_no"], old["scope"]["excluded_downloads"])

        status, new = joint_review.submit_review(
            joint_review.SubmissionRequest(credential=second["credential"], submitted_by="安全员丙")
        )
        self.assertEqual(status, 201)
        self.assertEqual(new["material_version"]["round"], 2)
        self.assertEqual(new["scope"]["excluded_downloads"], [])

        # 旧包与补充包的证据各自独立，不互相覆盖
        old_ids = {(item["module"], item["id"]) for item in old["submission"]["evidence"]}
        new_ids = {(item["module"], item["id"]) for item in new["submission"]["evidence"]}
        self.assertIn(("safety", 5), old_ids)
        self.assertNotIn(("safety", 5), new_ids)

    def test_invalid_credential_rejected(self):
        status, body = joint_review.submit_review(
            joint_review.SubmissionRequest(credential="invalid", submitted_by="安全员丙")
        )
        self.assertEqual(status, 403)
        self.assertFalse(body["ok"])

    def test_same_round_to_another_recipient_keeps_round(self):
        _, first = self.issue(recipient="外勤乙")
        status, other = self.issue(recipient="外勤丁")
        self.assertEqual(status, 201)
        self.assertEqual(other["download"]["round"], 1)
        self.assertFalse(other["reused"])
        self.assertNotEqual(other["download"]["download_no"], first["download"]["download_no"])
        self.assertEqual(other["download"]["basis_digest"], first["download"]["basis_digest"])
        # 原接收方重试仍回到原下载编号
        status, retried = self.issue(recipient="外勤乙")
        self.assertEqual(retried["download"]["download_no"], first["download"]["download_no"])
