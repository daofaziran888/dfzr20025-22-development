"""联审证据包：按轮签发开采方案及其必需的设备验收、安全材料。

本模块解决“开采方案只有本表 CSV，安全检查无法继续办理”的问题：

* 审核员按开采方案申请签发，服务在同一事务内固化方案、设备验收和安全材料快照；
* 只有该矿区已确认的设备验收和安全材料齐备时才签发，否则保留“未签发申请”并列出缺失项；
* 每个签发结果有唯一下载编号，重试下载编号可取得原签发说明、原签发给谁和原包所含材料；
* 后续材料撤回更正后再次导出会生成补充轮次，旧包与补充包的证据各自固化、互不覆盖；
* 外勤按下载编号签收，回执校验轮次与材料摘要；
* 安全检查提交复核时必须出示联审提交凭据，凭据只对应其材料版本及可继续办理范围。
"""
from __future__ import annotations

import hashlib
import io
import json
import zipfile
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field

from app.services import service_for
from app.store import store

MODULE = "joint_review"
EVIDENCE = (("equip_audit", "设备验收"), ("safety", "安全材料"))

router = APIRouter(prefix="/api/joint-review", tags=["联审证据包"])
plan_router = APIRouter(prefix="/api/plan", tags=["联审证据包"])


class ApplicationRequest(BaseModel):
    plan_id: int = Field(gt=0, description="所选开采方案的记录编号")
    auditor: str = Field(min_length=1, max_length=100, description="发起导出的审核员")
    recipient: str = Field(min_length=1, max_length=100, description="外勤接收方")
    round: int | None = Field(default=None, ge=1, description="指定轮次；留空则由证据变化自动定轮")
    remark: str | None = Field(default=None, max_length=500)


class ReceiptRequest(BaseModel):
    recipient: str = Field(min_length=1, max_length=100, description="签收材料包的外勤")
    round: int | None = Field(default=None, ge=1, description="安全检查回执上的轮次")
    material_digest: str | None = Field(default=None, description="安全检查回执上的材料摘要")
    safety_receipt: str | None = Field(default=None, max_length=200, description="安全检查回执编号")
    note: str | None = Field(default=None, max_length=500)


class SubmissionRequest(BaseModel):
    credential: str = Field(min_length=1, max_length=200, description="联审提交凭据")
    submitted_by: str = Field(min_length=1, max_length=100, description="提交复核的安全检查人员")
    remark: str | None = Field(default=None, max_length=500)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _copy(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False))


def _records() -> list[dict[str, Any]]:
    return store.rows(MODULE)


def _next_id(records: list[dict[str, Any]]) -> int:
    return max((int(row.get("id", 0)) for row in records), default=0) + 1


def _next_no(records: list[dict[str, Any]], kind: str, prefix: str) -> str:
    sequence = sum(1 for row in records if row.get("kind") == kind) + 1
    return f"{prefix}-{datetime.now(timezone.utc):%Y%m%d}-{sequence:04d}"


def _downloads(records: list[dict[str, Any]], plan_id: int | None = None) -> list[dict[str, Any]]:
    rows = [row for row in records if row.get("kind") == "download"]
    if plan_id is not None:
        rows = [row for row in rows if row.get("plan_id") == plan_id]
    return rows


def _latest(downloads: list[dict[str, Any]]) -> dict[str, Any] | None:
    """最新轮次；同一轮次有多个接收方时取最后一条签发。"""
    return max(downloads, key=lambda row: (int(row["round"]), int(row["id"]),), default=None)


def _same_issuance(download: dict[str, Any], auditor: str, recipient: str) -> bool:
    return download["auditor"] == auditor and download["recipient"] == recipient



def _evidence(zone: str) -> tuple[dict[str, list[dict[str, Any]]], list[str]]:
    """选出同一矿区已确认的设备验收和安全材料；返回快照及缺失项。"""
    snapshot: dict[str, list[dict[str, Any]]] = {}
    missing: list[str] = []
    for module, label in EVIDENCE:
        confirmed = [
            _copy(row) for row in store.rows(module)
            if str(row.get("矿区编号")) == zone and row.get("status") == "已确认"
        ]
        snapshot[module] = confirmed
        if not confirmed:
            missing.append(f"{label}（矿区 {zone}）")
    return snapshot, missing


def _basis(plan: dict[str, Any], evidence: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    return {"plan": plan, "evidence": evidence}


def _material_list(evidence: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    materials = []
    for module, label in EVIDENCE:
        for row in evidence[module]:
            materials.append({
                "module": module,
                "label": label,
                "id": row.get("id"),
                "digest": _digest(row),
            })
    return materials


def _statement(download: dict[str, Any], records: list[dict[str, Any]]) -> dict[str, Any]:
    """原签发说明：始终取自固化快照，后续撤回或补充不会改写。"""
    later = [
        row for row in _downloads(records, download["plan_id"])
        if int(row["round"]) > int(download["round"])
    ]
    later.sort(key=lambda row: int(row["round"]))
    receipts = [
        row for row in records
        if row.get("kind") == "receipt" and row.get("download_no") == download["download_no"]
    ]
    submissions = [
        row for row in records
        if row.get("kind") == "submission" and row.get("download_no") == download["download_no"]
    ]
    return {
        "download_no": download["download_no"],
        "application_no": download["application_no"],
        "round": download["round"],
        "round_label": f"第{download['round']}轮",
        "issued_at": download["issued_at"],
        "issued_to": {
            "auditor": download["auditor"],
            "recipient": download["recipient"],
        },
        "plan": _copy(download["snapshot"]["plan"]),
        "materials": _material_list(download["snapshot"]["evidence"]),
        "basis_digest": download["basis_digest"],
        "file_name": download["file_name"],
        "file_sha256": download["file_sha256"],
        "credential": download["credential"],
        "superseded_by": later[0]["download_no"] if later else None,
        "current": not later,
        "receipts": [_copy(row) for row in receipts],
        "submissions": [row["submission_no"] for row in submissions],
    }


def _sanitize(value: Any) -> Any:
    text = "" if value is None else str(value)
    if text.startswith(("=", "+", "-", "@")):
        return "'" + text
    return value


def _csv(module: str, rows: list[dict[str, Any]]) -> str:
    service = service_for(module)
    fields = list(service.LIST_FIELDS) if service else []
    output = io.StringIO()
    output.write("﻿")
    import csv as csv_module

    writer = csv_module.writer(output, lineterminator="\n")
    writer.writerow(["id", *fields, "status"])
    for row in rows:
        values = [row.get("id"), *(row.get(field, "") for field in fields), row.get("status", "")]
        writer.writerow([_sanitize(value) for value in values])
    return output.getvalue()


def _zip_bytes(download: dict[str, Any]) -> bytes:
    """由固化快照生成确定性压缩包；重试下载得到同一签发文件。"""
    evidence = download["snapshot"]["evidence"]
    manifest = {
        "format": "矿山联审证据包/1",
        "download_no": download["download_no"],
        "application_no": download["application_no"],
        "round": download["round"],
        "issued_at": download["issued_at"],
        "issued_to": {"auditor": download["auditor"], "recipient": download["recipient"]},
        "plan": download["snapshot"]["plan"],
        "evidence": {
            module: [
                {"id": row.get("id"), "digest": _digest(row), "record": row}
                for row in evidence[module]
            ]
            for module, _ in EVIDENCE
        },
        "basis_digest": download["basis_digest"],
        "credential": download["credential"],
        "note": (
            f"本包为第{download['round']}轮签发材料，方案、设备验收与安全材料均取自同一轮固化快照。"
            "后续补充包或撤回更正不会改变本包证据。"
        ),
    }
    labels = dict(EVIDENCE)
    lines = [
        "矿山联审证据包签发说明",
        f"下载编号：{download['download_no']}",
        f"受理编号：{download['application_no']}",
        f"轮次：第{download['round']}轮",
        f"签发时间：{download['issued_at']}",
        f"审核员：{download['auditor']}",
        f"外勤接收方：{download['recipient']}",
        f"方案编号：{download['snapshot']['plan'].get('方案编号', '')}",
        f"矿区编号：{download['snapshot']['plan'].get('矿区编号', '')}",
    ]
    for module, _ in EVIDENCE:
        ids = "、".join(str(row.get("id")) for row in evidence[module])
        lines.append(f"{labels[module]}：{len(evidence[module])} 项（记录 {ids}）")
    lines.extend([
        f"轮次依据摘要：{download['basis_digest']}",
        f"联审提交凭据：{download['credential']}",
        "",
        "同一文件包内的方案与材料属于同一轮有效依据；撤回更正后的补充包另立轮次，不覆盖本包。",
    ])
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        def add(name: str, data: bytes) -> None:
            entry = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.external_attr = 0o600 << 16
            archive.writestr(entry, data)

        add("manifest.json", json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8"))
        add("签发说明.txt", "\n".join(lines).encode("utf-8"))
        add("plan.csv", _csv("plan", [download["snapshot"]["plan"]]).encode("utf-8"))
        add("equip_audit.csv", _csv("equip_audit", evidence["equip_audit"]).encode("utf-8"))
        add("safety.csv", _csv("safety", evidence["safety"]).encode("utf-8"))
    return buffer.getvalue()


def _file_response(download: dict[str, Any]) -> Response:
    content = _zip_bytes(download)
    digest = hashlib.sha256(content).hexdigest()
    if digest != download["file_sha256"]:  # 固化文件损坏，绝不能换发另一份材料
        raise HTTPException(500, "签发文件摘要与固化记录不一致，请按原受理重新核验")
    return Response(
        content=content,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{download["file_name"]}"',
            "X-Download-No": download["download_no"],
            "X-Round": str(download["round"]),
            "X-Basis-Digest": download["basis_digest"],
            "ETag": f'"{download["file_sha256"]}"',
        },
    )


def _issue(
    records: list[dict[str, Any]], application: dict[str, Any], plan: dict[str, Any],
    evidence: dict[str, list[dict[str, Any]]], round_no: int,
) -> dict[str, Any]:
    basis = _basis(plan, evidence)
    download = {
        "id": _next_id(records),
        "kind": "download",
        "download_no": _next_no(records, "download", "JR-DL"),
        "application_no": application["application_no"],
        "plan_id": plan["id"],
        "plan_no": plan.get("方案编号"),
        "zone": plan.get("矿区编号"),
        "round": round_no,
        "auditor": application["auditor"],
        "recipient": application["recipient"],
        "issued_at": _now(),
        "basis_digest": _digest(basis),
        "snapshot": basis,
        "credential": "jrcred_" + uuid4().hex,
        "file_name": f"joint-review-{application['plan_id']}-round{round_no}.zip",
        "file_sha256": "",
    }
    download["file_sha256"] = hashlib.sha256(_zip_bytes(download)).hexdigest()
    records.append(download)
    application["status"] = "已签发"
    application["issued_download_no"] = download["download_no"]
    application["round"] = round_no
    return download


def _reuse(
    records: list[dict[str, Any]], application: dict[str, Any], download: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    application["status"] = "已签发"
    application["issued_download_no"] = download["download_no"]
    application["round"] = download["round"]
    application["reused"] = True
    records.append(application)
    return 201, {
        "ok": True,
        "message": f"沿用第{download['round']}轮原签发材料，未另发新包",
        "application": _copy(application),
        "download": _statement(download, records),
        "credential": download["credential"],
        "file_url": f"/api/joint-review/downloads/{download['download_no']}/file",
        "reused": True,
    }


def _body(records: list[dict[str, Any]], application: dict[str, Any], download: dict[str, Any]) -> dict[str, Any]:
    return {
        "ok": True,
        "message": f"联审证据包已按第{download['round']}轮签发",
        "application": _copy(application),
        "download": _statement(download, records),
        "credential": download["credential"],
        "file_url": f"/api/joint-review/downloads/{download['download_no']}/file",
        "reused": False,
    }


def apply_for_package(
    payload: ApplicationRequest,
) -> tuple[int, dict[str, Any]]:
    """登记签发申请；证据齐备即按轮签发，否则保留未签发申请。"""
    with store.edit(MODULE):
        records = _records()
        plan = next(
            (row for row in store.rows("plan") if row.get("id") == payload.plan_id),
            None,
        )
        if plan is None:
            return 404, {"ok": False, "message": f"开采方案 {payload.plan_id} 不存在或已归档"}
        evidence, missing = _evidence(str(plan.get("矿区编号", "")))
        application = {
            "id": _next_id(records),
            "kind": "application",
            "application_no": _next_no(records, "application", "JR"),
            "plan_id": payload.plan_id,
            "plan_no": plan.get("方案编号"),
            "zone": plan.get("矿区编号"),
            "auditor": payload.auditor,
            "recipient": payload.recipient,
            "requested_round": payload.round,
            "status": "未签发",
            "missing": list(missing),
            "created_at": _now(),
            "issued_download_no": None,
            "round": None,
            "reused": False,
            "remark": payload.remark,
        }
        plan_snapshot = _copy(plan)
        downloads = _downloads(records, payload.plan_id)
        latest = _latest(downloads)

        def clone_round(source: dict[str, Any], round_no: int) -> dict[str, Any]:
            """同一轮材料另发给其他外勤：沿用该轮固化快照，另给下载编号和凭据。"""
            clone = _copy(source)
            clone["id"] = _next_id(records)
            clone["download_no"] = _next_no(records, "download", "JR-DL")
            clone["application_no"] = application["application_no"]
            clone["auditor"] = payload.auditor
            clone["recipient"] = payload.recipient
            clone["round"] = round_no
            clone["issued_at"] = _now()
            clone["credential"] = "jrcred_" + uuid4().hex
            clone["file_name"] = f"joint-review-{application['plan_id']}-round{round_no}.zip"
            clone["file_sha256"] = hashlib.sha256(_zip_bytes(clone)).hexdigest()
            records.append(clone)
            application["status"] = "已签发"
            application["issued_download_no"] = clone["download_no"]
            application["round"] = round_no
            records.append(application)
            return clone

        if payload.round is not None:
            same = next(
                (
                    row for row in downloads
                    if int(row["round"]) == payload.round
                    and _same_issuance(row, payload.auditor, payload.recipient)
                ),
                None,
            )
            if same is not None:
                return _reuse(records, application, same)
            if latest is None and payload.round != 1:
                return 409, {
                    "ok": False,
                    "application": _copy(application),
                    "message": "首轮签发轮次必须为第1轮",
                }
            same_round = next(
                (row for row in downloads if int(row["round"]) == payload.round), None
            )
            if same_round is not None:
                download = clone_round(same_round, payload.round)
                return 201, _body(records, application, download)
            if latest is not None and payload.round != int(latest["round"]) + 1:
                return 409, {
                    "ok": False,
                    "application": _copy(application),
                    "message": f"轮次需顺序签发，本轮应为第{int(latest['round']) + 1}轮",
                }
            round_no = payload.round
        else:
            basis_digest = _digest(_basis(plan_snapshot, evidence))
            if latest is not None and latest["basis_digest"] == basis_digest:
                same = next(
                    (
                        row for row in downloads
                        if int(row["round"]) == int(latest["round"])
                        and _same_issuance(row, payload.auditor, payload.recipient)
                    ),
                    None,
                )
                if same is not None:
                    # 下载中断后按原受理重试：沿用原签发说明和原下载编号。
                    return _reuse(records, application, same)
                # 证据未变化，只是另发给另一位外勤：同一轮材料另立下载编号。
                download = clone_round(latest, int(latest["round"]))
                return 201, _body(records, application, download)
            round_no = 1 if latest is None else int(latest["round"]) + 1

        if missing:
            records.append(application)
            return 422, {
                "ok": False,
                "message": f"缺少必需依据：{'、'.join(missing)}，申请已保留但未签发",
                "application": _copy(application),
                "missing": list(missing),
                "status": "未签发",
            }

        download = _issue(records, application, plan_snapshot, evidence, round_no)
        records.append(application)
        return 201, _body(records, application, download)


def issue_retained(application_no: str) -> tuple[int, dict[str, Any]]:
    """补齐依据后，对原先保留的未签发申请重新核验并签发。"""
    with store.edit(MODULE):
        records = _records()
        application = next(
            (row for row in records
             if row.get("kind") == "application" and row.get("application_no") == application_no),
            None,
        )
        if application is None:
            return 404, {"ok": False, "message": f"联审申请 {application_no} 不存在"}
        if application.get("status") == "已签发":
            download = next(
                (row for row in records
                 if row.get("kind") == "download"
                 and row.get("download_no") == application.get("issued_download_no")),
                None,
            )
            if download is not None:
                return 200, {
                    "ok": True,
                    "message": "该申请已经签发，沿用原签发说明",
                    "application": _copy(application),
                    "download": _statement(download, records),
                    "credential": download["credential"],
                    "file_url": f"/api/joint-review/downloads/{download['download_no']}/file",
                    "reused": True,
                }
        plan = next(
            (row for row in store.rows("plan") if row.get("id") == application["plan_id"]), None
        )
        if plan is None:
            return 404, {"ok": False, "message": f"开采方案 {application['plan_id']} 不存在或已归档"}
        evidence, missing = _evidence(str(plan.get("矿区编号", "")))
        application["missing"] = list(missing)
        if missing:
            return 422, {
                "ok": False,
                "message": f"缺少必需依据：{'、'.join(missing)}，申请继续保留但未签发",
                "application": _copy(application),
                "missing": list(missing),
                "status": "未签发",
            }
        downloads = _downloads(records, application["plan_id"])
        latest = _latest(downloads)
        round_no = 1 if latest is None else int(latest["round"]) + 1
        download = _issue(records, application, _copy(plan), evidence, round_no)
        return 201, _body(records, application, download)


def download_statement(download_no: str) -> tuple[int, dict[str, Any]]:
    records = _records()
    download = next(
        (row for row in records
         if row.get("kind") == "download" and row.get("download_no") == download_no),
        None,
    )
    if download is None:
        return 404, {"ok": False, "message": f"下载编号 {download_no} 不存在"}
    return 200, {"ok": True, "statement": _statement(download, records)}


def download_file(download_no: str):
    records = _records()
    download = next(
        (row for row in records
         if row.get("kind") == "download" and row.get("download_no") == download_no),
        None,
    )
    if download is None:
        raise HTTPException(404, f"下载编号 {download_no} 不存在")
    return _file_response(download)


def application_detail(application_no: str) -> tuple[int, dict[str, Any]]:
    records = _records()
    application = next(
        (row for row in records
         if row.get("kind") == "application" and row.get("application_no") == application_no),
        None,
    )
    if application is None:
        return 404, {"ok": False, "message": f"联审申请 {application_no} 不存在"}
    body: dict[str, Any] = {"ok": True, "application": _copy(application)}
    if application.get("issued_download_no"):
        download = next(
            (row for row in records
             if row.get("kind") == "download"
             and row.get("download_no") == application["issued_download_no"]),
            None,
        )
        if download is not None:
            body["statement"] = _statement(download, records)
            body["file_url"] = f"/api/joint-review/downloads/{download['download_no']}/file"
    return 200, body


def add_receipt(download_no: str, payload: ReceiptRequest) -> tuple[int, dict[str, Any]]:
    """外勤签收材料包，并按安全检查回执核对同一轮资料。"""
    with store.edit(MODULE):
        records = _records()
        download = next(
            (row for row in records
             if row.get("kind") == "download" and row.get("download_no") == download_no),
            None,
        )
        if download is None:
            return 404, {"ok": False, "message": f"下载编号 {download_no} 不存在"}
        if payload.round is not None and payload.round != int(download["round"]):
            return 409, {
                "ok": False,
                "message": (
                    f"回执轮次为第{payload.round}轮，材料包为第{download['round']}轮，"
                    "不能核对同一轮资料"
                ),
                "expected_round": download["round"],
            }
        if payload.material_digest and payload.material_digest != download["basis_digest"]:
            return 409, {
                "ok": False,
                "message": "回执材料摘要与材料包不一致，不能签收",
                "expected_digest": download["basis_digest"],
            }
        existing = next(
            (row for row in records
             if row.get("kind") == "receipt"
             and row.get("download_no") == download_no
             and row.get("recipient") == payload.recipient),
            None,
        )
        if existing is not None:
            return 200, {
                "ok": True,
                "message": "该外勤已签收本材料包，沿用原回执",
                "receipt": _copy(existing),
                "round_match": True,
                "reused": True,
            }
        receipt = {
            "id": _next_id(records),
            "kind": "receipt",
            "receipt_no": _next_no(records, "receipt", "JR-RC"),
            "download_no": download_no,
            "round": download["round"],
            "recipient": payload.recipient,
            "material_digest": download["basis_digest"],
            "safety_receipt": payload.safety_receipt,
            "signed_at": _now(),
            "matches_recipient": payload.recipient == download["recipient"],
            "note": payload.note,
        }
        records.append(receipt)
        return 201, {
            "ok": True,
            "message": f"已按第{download['round']}轮资料签收联审材料包",
            "receipt": _copy(receipt),
            "round_match": True,
            "reused": False,
        }


def _later_downloads(records: list[dict[str, Any]], download: dict[str, Any]) -> list[dict[str, Any]]:
    later = [
        row for row in _downloads(records, download["plan_id"])
        if int(row["round"]) > int(download["round"])
    ]
    later.sort(key=lambda row: int(row["round"]))
    return later


def _scope(records: list[dict[str, Any]], download: dict[str, Any]) -> dict[str, Any]:
    later = _later_downloads(records, download)
    evidence = download["snapshot"]["evidence"]
    ids = [
        f"{module}:{row.get('id')}"
        for module, _ in EVIDENCE
        for row in evidence[module]
    ]
    return {
        "round": download["round"],
        "download_no": download["download_no"],
        "plan_no": download["plan_no"],
        "evidence_ids": ids,
        "allowed_actions": ["提交复核", "现场核查"],
        "excluded_downloads": [row["download_no"] for row in later],
        "description": (
            f"仅限第{download['round']}轮签发材料（{download['download_no']}）；"
            "后续补充包或更正材料不并入本次复核范围"
        ),
    }


def submit_review(payload: SubmissionRequest) -> tuple[int, dict[str, Any]]:
    """安全检查提交复核：凭据辨识材料版本与可继续办理范围。"""
    with store.edit(MODULE):
        records = _records()
        download = next(
            (row for row in records
             if row.get("kind") == "download" and row.get("credential") == payload.credential),
            None,
        )
        if download is None:
            return 403, {"ok": False, "message": "联审提交凭据无效，无法辨识材料版本"}
        existing = next(
            (row for row in records
             if row.get("kind") == "submission"
             and row.get("credential") == payload.credential
             and row.get("submitted_by") == payload.submitted_by),
            None,
        )
        if existing is not None:
            return 200, {
                "ok": True,
                "message": "该凭据已提交复核，沿用原提交记录",
                "submission": _copy(existing),
                "material_version": _copy(existing["material_version"]),
                "scope": _copy(existing["scope"]),
                "reused": True,
            }
        scope = _scope(records, download)
        evidence = download["snapshot"]["evidence"]
        submission = {
            "id": _next_id(records),
            "kind": "submission",
            "submission_no": _next_no(records, "submission", "JR-SUB"),
            "credential": payload.credential,
            "download_no": download["download_no"],
            "application_no": download["application_no"],
            "plan_id": download["plan_id"],
            "round": download["round"],
            "submitted_by": payload.submitted_by,
            "submitted_at": _now(),
            "material_version": {
                "round": download["round"],
                "download_no": download["download_no"],
                "basis_digest": download["basis_digest"],
            },
            "scope": scope,
            "evidence": [
                {"module": module, "id": row.get("id"), "digest": _digest(row)}
                for module, _ in EVIDENCE
                for row in evidence[module]
            ],
            "remark": payload.remark,
        }
        records.append(submission)
        return 201, {
            "ok": True,
            "message": f"复核提交凭据已核验，材料版本为第{download['round']}轮",
            "submission": _copy(submission),
            "material_version": _copy(submission["material_version"]),
            "scope": _copy(scope),
            "reused": False,
        }


def list_applications(
    plan_id: int | None = None, status: str | None = None,
    page: int = 1, size: int = 20,
) -> dict[str, Any]:
    rows = [row for row in _records() if row.get("kind") == "application"]
    if plan_id is not None:
        rows = [row for row in rows if row.get("plan_id") == plan_id]
    if status:
        rows = [row for row in rows if row.get("status") == status]
    rows.sort(key=lambda row: int(row["id"]), reverse=True)
    start = (page - 1) * size
    return {"items": [_copy(row) for row in rows[start:start + size]], "total": len(rows), "page": page, "size": size}


def list_downloads(plan_id: int | None = None, page: int = 1, size: int = 20) -> dict[str, Any]:
    rows = _downloads(_records(), plan_id)
    rows.sort(key=lambda row: int(row["id"]), reverse=True)
    records = _records()
    start = (page - 1) * size
    return {
        "items": [_statement(row, records) for row in rows[start:start + size]],
        "total": len(rows), "page": page, "size": size,
    }


def list_submissions(page: int = 1, size: int = 20) -> dict[str, Any]:
    rows = [row for row in _records() if row.get("kind") == "submission"]
    rows.sort(key=lambda row: int(row["id"]), reverse=True)
    start = (page - 1) * size
    return {"items": [_copy(row) for row in rows[start:start + size]], "total": len(rows), "page": page, "size": size}


# ---------- HTTP 路由 ----------


@router.post("/applications", status_code=201, summary="按轮申请并签发联审证据包")
def http_apply(payload: ApplicationRequest):
    status, body = apply_for_package(payload)
    if status >= 400:
        raise HTTPException(status, detail=body)
    return body


@router.get("/applications", summary="查询签发申请（含未签发申请）")
def http_applications(
    plan_id: int | None = Query(default=None),
    status: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=200),
):
    return list_applications(plan_id, status, page, size)


@router.get("/applications/{application_no}", summary="按原受理取得签发说明")
def http_application(application_no: str):
    status, body = application_detail(application_no)
    if status >= 400:
        raise HTTPException(status, detail=body)
    return body


@router.post("/applications/{application_no}/issue", status_code=201, summary="补齐依据后重试未签发申请")
def http_issue_retained(application_no: str):
    status, body = issue_retained(application_no)
    if status >= 400:
        raise HTTPException(status, detail=body)
    return body


@router.get("/downloads", summary="查询已签发材料包")
def http_downloads(
    plan_id: int | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=200),
):
    return list_downloads(plan_id, page, size)


@router.get("/downloads/{download_no}", summary="按下载编号重取签发说明")
def http_statement(download_no: str):
    status, body = download_statement(download_no)
    if status >= 400:
        raise HTTPException(status, detail=body)
    return body


@router.get("/downloads/{download_no}/file", summary="下载带方案和必需证据的联审材料包")
def http_file(download_no: str):
    return download_file(download_no)


@router.post("/downloads/{download_no}/receipts", status_code=201, summary="外勤签收并按安全检查回执核对轮次")
def http_receipt(download_no: str, payload: ReceiptRequest):
    status, body = add_receipt(download_no, payload)
    if status >= 400:
        raise HTTPException(status, detail=body)
    return body


@router.post("/submissions", status_code=201, summary="安全检查凭联审提交凭据提交复核")
def http_submission(payload: SubmissionRequest):
    status, body = submit_review(payload)
    if status >= 400:
        raise HTTPException(status, detail=body)
    return body


@router.get("/submissions", summary="查询复核提交记录")
def http_submissions(
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=200),
):
    return list_submissions(page, size)


@plan_router.get("/{entry_id}/export/joint-review", summary="审核员导出所选方案及本轮必需证据")
def http_export_plan(
    entry_id: int,
    auditor: str = Query(..., min_length=1),
    recipient: str = Query(..., min_length=1),
    round: int | None = Query(default=None, ge=1),
    format: str = Query(default="file", pattern="^(file|statement)$"),
):
    status, body = apply_for_package(
        ApplicationRequest(plan_id=entry_id, auditor=auditor, recipient=recipient, round=round)
    )
    if status >= 400:
        raise HTTPException(status, detail=body)
    if format == "statement":
        return body
    download = next(
        row for row in _records()
        if row.get("kind") == "download" and row.get("download_no") == body["download"]["download_no"]
    )
    return _file_response(download)
