# -*- coding: utf-8 -*-
"""Run state and the append-only verdict log.

Each log line carries the hash of the previous line, so later edits are
detectable (``verify_chain``). Records are never rewritten; delivery results
are appended as their own lines.
"""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple

logger = logging.getLogger(__name__)

GENESIS = "0" * 64


def _canonical(record: Dict[str, Any]) -> str:
    return json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class Store:
    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.state_path = self.data_dir / "state.json"
        self.log_dir = self.data_dir / "verdicts"
        self.outbox_dir = self.data_dir / "outbox"

    # -- state ---------------------------------------------------------------
    def load_state(self) -> Dict[str, Any]:
        if not self.state_path.exists():
            return {}
        try:
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            # A broken state file must stop the run: guessing would re-send
            # reports or mark old filings as new.
            raise RuntimeError(f"State file is unreadable: {self.state_path}")

    def save_state(self, state: Dict[str, Any]) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        persistent = {key: value for key, value in state.items() if not key.startswith("_")}
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(persistent, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
        tmp.replace(self.state_path)

    # -- outbox: reports that could not be delivered -----------------------------
    def save_outbox(self, report_key: str, messages: List[str], meta: Dict[str, Any]) -> None:
        self.outbox_dir.mkdir(parents=True, exist_ok=True)
        name = hashlib.sha256(report_key.encode("utf-8")).hexdigest()[:16]
        payload = {"report_key": report_key, "messages": messages, **meta}
        tmp = self.outbox_dir / f"{name}.tmp"
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self.outbox_dir / f"{name}.json")

    def load_outbox(self) -> List[Tuple[Path, Dict[str, Any]]]:
        if not self.outbox_dir.exists():
            return []
        items = []
        for path in sorted(self.outbox_dir.glob("*.json"), key=lambda item: item.stat().st_mtime):
            try:
                items.append((path, json.loads(path.read_text(encoding="utf-8"))))
            except (OSError, json.JSONDecodeError):
                logger.error("Unreadable outbox file skipped: %s", path.name)
        return items

    # -- verdict log ---------------------------------------------------------
    def _log_path(self, trade_date: str) -> Path:
        return self.log_dir / f"{trade_date[:4]}.jsonl"

    def _last_hash(self, trade_date: str) -> str:
        paths = sorted(self.log_dir.glob("*.jsonl")) if self.log_dir.exists() else []
        paths = [path for path in paths if path.name <= self._log_path(trade_date).name]
        for path in reversed(paths):
            lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
            if lines:
                return json.loads(lines[-1])["hash"]
        return GENESIS

    def append(self, trade_date: str, record: Dict[str, Any]) -> Dict[str, Any]:
        self.log_dir.mkdir(parents=True, exist_ok=True)
        body = {key: value for key, value in record.items() if key not in ("hash", "prev_hash")}
        body["prev_hash"] = self._last_hash(trade_date)
        body["hash"] = hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()
        with self._log_path(trade_date).open("a", encoding="utf-8") as handle:
            handle.write(_canonical(body) + "\n")
        return body

    def iter_records(self) -> Iterator[Dict[str, Any]]:
        if not self.log_dir.exists():
            return
        for path in sorted(self.log_dir.glob("*.jsonl")):
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    yield json.loads(line)

    def verify_chain(self) -> Tuple[bool, List[str]]:
        problems: List[str] = []
        previous = GENESIS
        for index, record in enumerate(self.iter_records(), start=1):
            body = {key: value for key, value in record.items() if key != "hash"}
            if body.get("prev_hash") != previous:
                problems.append(f"record {index}: prev_hash mismatch")
            if hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest() != record.get("hash"):
                problems.append(f"record {index}: content hash mismatch")
            previous = record.get("hash", "")
        return (not problems, problems)
