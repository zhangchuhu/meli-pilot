"""Concrete production assembly for the standalone outfit-swap table runner."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import parse_qs, urlsplit

from scripts import (
    ark_vision_qc,
    event_log,
    image_qc,
    infographic_text,
    prompt_builder,
    reference_selector,
    task_state,
    vision_qc,
)
from scripts.lark_runner import LarkBaseClient, RecordPage
from scripts.run_record import (
    ComparativeQCRequest, PlanningStopped, QCRequest, RecordContext,
    RecordResult, RecordServices, run_record,
)
from scripts.run_table import (
    BaseField,
    PaidCallStopped,
    PreflightError,
    ProductionRecordServicesFactory,
    RecordBaseScope,
    SeedreamGeneratorAdapter,
    TableConfig,
    TableResult,
    TableRuntime,
    TableSchema,
    TableSchedulerError,
    TableScope,
    run_table,
    _qc_paid_checkpoint,
)


_SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")
_ORDINARY = frozenset({
    "front", "front three-quarter", "side", "back three-quarter", "back",
})
_CLASSIFICATIONS = _ORDINARY | frozenset({"detail or flat lay", "infographic"})
SOURCE_ANGLE_ALIASES = {
    "front-close": "detail or flat lay",
    "front close-up": "detail or flat lay",
    "close-up front": "detail or flat lay",
}
_DETAIL_DEFINITION = {
    "name": "处理明细", "type": "text", "style": {"type": "plain"},
}
_SAFE_FACT_CODE = re.compile(
    r"[a-z][a-z0-9_-]{0,47}:[a-z0-9][a-z0-9_-]{0,79}\Z",
)
_MAX_GARMENT_FACTS = 64
_INSTANCE_CODES = {
    "dress": "dress", "top": "upper garment", "skirt": "skirt",
    "pants": "pants", "jacket": "jacket", "coat": "coat",
    "undergarment": "undergarment", "other": "garment",
}


def _qc_schema_contract() -> str:
    ordinary_example = {
        "schema_version": 1,
        "candidate": "COPY_THE_REQUESTED_CANDIDATE_EXACTLY",
        "scores": {
            "garment_construction": 90,
            "color_material": 90,
            "garment_details": 90,
            "target_preservation": 90,
            "text_layout": None,
        },
        "critical_defects": [],
        "primary_defect": None,
        "evidence": ["One concise visible observation."],
        "confidence": 0.90,
        "decision": "accept",
        "exact_text": None,
        "added_text": None,
        "missing_text": None,
        "instances_exact": None,
        "panel_count_exact": None,
        "panel_layout_exact": None,
    }
    return (
        "Each visual-QC object has exactly schema_version(integer 1), candidate, scores, "
        "critical_defects, primary_defect, evidence, confidence, decision, exact_text, "
        "added_text, missing_text, instances_exact, panel_count_exact, panel_layout_exact. "
        "scores has garment_construction, color_material, garment_details, target_preservation "
        "integer 0..100 and text_layout integer 0..100 for infographic or null otherwise. "
        "decision is accept, reject, or retry. Defects use only "
        + json.dumps(sorted(code.value for code in vision_qc.DefectCode), separators=(",", ":"))
        + ". evidence must be a JSON array of non-empty strings, never one string. "
          "confidence must be a JSON decimal from 0 through 1, never a percentage. "
          "For infographic exactness booleans are required and added_text/missing_text are "
          "literal arrays; for ordinary all six exactness fields are null. "
          "target_preservation evaluates only the target person's face, identity, body, pose, "
          "crop, composition, hands, feet, shoes, carried objects, background, lighting, and "
          "shadows. The target's original clothing is intentionally replaced: never reduce "
          "target_preservation because the original clothing is absent. Evaluate the replacement "
          "garment against the ordered garment references. Exact ordinary JSON type example: "
        + json.dumps(ordinary_example, ensure_ascii=False, separators=(",", ":"))
    )
_FACT_LABELS = {
    "garment_type": "Garment type evidence",
    "sleeves": "Sleeve construction evidence",
    "neckline": "Neckline evidence",
    "closure": "Closure evidence",
    "silhouette": "Silhouette evidence",
    "material": "Material-family evidence",
    "color": "Color-family evidence",
    "collar_shape": "Collar-shape evidence",
    "collar_size": "Collar-size evidence",
    "placket": "Placket evidence",
    "closure_type": "Closure-type evidence",
    "closure_state": "Closure-state evidence",
    "sleeve_length": "Sleeve-length evidence",
    "sleeve_coverage": "Sleeve-coverage evidence",
    "cuff": "Cuff evidence",
    "front_style": "Front-style evidence",
    "undergarment_visibility": "Undergarment-visibility evidence",
    "trim": "Trim evidence",
}
_REQUIRED_FACT_TEMPLATES = {
    "color:ivory": "Use the evidenced ivory color.",
    "material:lace": "Preserve the evidenced lace material.",
    "trim:lace": "Preserve the evidenced lace trim and edge details.",
    "closure_state:closed": "Keep the evidenced closure closed.",
    "cuff:present": "Preserve both evidenced cuffs.",
}
_FORBIDDEN_FACT_TEMPLATES = {
    "neckline:v-neck": "Use no V-neck construction.",
    "front_style:open-cardigan": "Use no open-cardigan front.",
    "undergarment_visibility:exposed-straps":
        "Show no exposed undergarment straps.",
}


class RecordMaterializationError(ValueError):
    """Raised for one record's missing, corrupt, or unsupported input bytes."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class SharedArkGate:
    """Bound every planning and QC request to one stop-aware semaphore."""

    def __init__(
            self, client: object, *, semaphore: threading.BoundedSemaphore,
            stop_signal: object,
    ) -> None:
        self._client = client
        self._semaphore = semaphore
        self._stop = stop_signal
        self._count = 0
        self._count_lock = threading.Lock()

    @property
    def request_count(self) -> int:
        with self._count_lock:
            return self._count

    def complete_json(
            self, *, system_prompt: str, user_prompt: str,
            images: Sequence[Path], checkpoint: object,
    ) -> str:
        if not callable(checkpoint):
            raise TableSchedulerError("Ark request checkpoint is missing")
        complete = getattr(self._client, "complete_json", None)
        if not callable(complete):
            raise TableSchedulerError("Ark client has no JSON completion boundary")
        with self._semaphore:
            try:
                checkpoint()
            except Exception:
                self._set_stop()
                raise PaidCallStopped("durable state changed before Ark request") from None
            if not self._start_paid():
                raise PaidCallStopped("global stop blocked Ark request")
            with self._count_lock:
                self._count += 1
            try:
                return complete(
                    system_prompt=system_prompt, user_prompt=user_prompt,
                    images=images,
                )
            except Exception:
                self._set_stop()
                raise
            finally:
                self._finish_paid()

    def _start_paid(self) -> bool:
        start = getattr(self._stop, "try_start_paid", None)
        if callable(start):
            return bool(start())
        check = getattr(self._stop, "is_set", None)
        return callable(check) and not bool(check())

    def _finish_paid(self) -> None:
        finish = getattr(self._stop, "finish_paid", None)
        if callable(finish):
            finish()

    def _set_stop(self) -> None:
        setter = getattr(self._stop, "set", None)
        if callable(setter):
            setter()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _run_id() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def _directory_path_from_env(
        environ: Mapping[str, str], name: str, default: Path,
) -> Path:
    raw = environ.get(name)
    path = Path(raw).expanduser() if isinstance(raw, str) and raw.strip() else default
    return path.resolve(strict=False)


def _directory_from_env(environ: Mapping[str, str], name: str, default: Path) -> Path:
    resolved = _directory_path_from_env(environ, name, default)
    if resolved.exists() and (not resolved.is_dir() or resolved.is_symlink()):
        raise TableSchedulerError(f"{name} is not a safe directory")
    resolved.mkdir(parents=True, exist_ok=True, mode=0o700)
    return resolved


def _file_from_env(environ: Mapping[str, str], name: str, default: str) -> Path:
    raw = environ.get(name, default)
    path = Path(raw).expanduser().resolve(strict=False)
    if not path.is_file() or path.is_symlink():
        raise TableSchedulerError(f"{name} does not identify a regular file")
    return path


def _executable_from_env(
        environ: Mapping[str, str], name: str, default: str,
) -> str:
    raw = environ.get(name, default)
    if not isinstance(raw, str) or not raw.strip():
        raise TableSchedulerError(f"{name} does not identify an executable")
    candidate = raw.strip()
    resolved = shutil.which(candidate)
    if resolved is None:
        raise TableSchedulerError(f"{name} does not identify an executable")
    return resolved


def _require_dependencies(environ: Mapping[str, str]) -> str:
    for name in ("ARK_API_KEY", "ARK_VISION_MODEL"):
        value = environ.get(name)
        if not isinstance(value, str) or not value.strip():
            raise TableSchedulerError(f"missing required environment variable: {name}")
    for executable in ("ffmpeg", "ffprobe"):
        if shutil.which(executable) is None:
            raise TableSchedulerError(f"missing required executable: {executable}")
    return _executable_from_env(environ, "OUTFIT_SWAP_LARK_CLI", "lark-cli")


def _require_python(version_info: Sequence[int]) -> None:
    if tuple(version_info[:2]) < (3, 10):
        raise TableSchedulerError("Python 3.10 or newer is required")


def _make_ark_client(
        environ: Mapping[str, str], *, response_archive_dir: Path | None = None,
) -> ark_vision_qc.ArkVisionClient:
    try:
        return ark_vision_qc.ArkVisionClient(
            environ=environ, response_archive_dir=response_archive_dir,
        )
    except ValueError:
        raise TableSchedulerError("Ark timeout configuration is invalid") from None


def _transcode_to_png(source: Path, output: Path) -> Path:
    if output.exists() or output.is_symlink():
        raise RecordMaterializationError("invalid-source")
    try:
        result = subprocess.run(
            [
                "ffmpeg", "-v", "error", "-n", "-i", str(source),
                "-frames:v", "1", "-f", "image2", str(output),
            ],
            shell=False, capture_output=True, text=True, check=False, timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise RecordMaterializationError("invalid-source") from None
    if result.returncode != 0 or not output.is_file():
        raise RecordMaterializationError("invalid-source")
    try:
        verified = image_qc.validate_decodable_raster(output)
    except image_qc.ImageQCError:
        raise RecordMaterializationError("invalid-source") from None
    if verified.codec_name != "png":
        raise RecordMaterializationError("invalid-source")
    return output


def _canonicalize_download(
        provisional: Path, info: image_qc.ImageInfo,
) -> Path:
    suffix = {
        "mjpeg": ".jpg", "png": ".png", "webp": ".webp", "gif": ".gif",
    }.get(info.codec_name)
    if suffix is not None:
        output = provisional.with_suffix(suffix)
        if output != provisional:
            if output.exists() or output.is_symlink():
                raise RecordMaterializationError("invalid-source")
            provisional.rename(output)
        return output
    output = provisional.with_name(provisional.stem + "-normalized.png")
    converted = _transcode_to_png(provisional, output)
    try:
        provisional.unlink()
    except OSError:
        raise RecordMaterializationError("invalid-source") from None
    return converted


def _bounded_garment_facts(
        required: tuple[str, ...], forbidden: tuple[str, ...],
) -> prompt_builder.GarmentFacts:
    codes = required + forbidden
    if (not codes or len(codes) > _MAX_GARMENT_FACTS
            or any(_SAFE_FACT_CODE.fullmatch(code) is None for code in codes)
            or len(set(codes)) != len(codes)):
        raise TableSchedulerError(
            "Ark garment facts are not safe category:value codes",
        )

    def label(category: str) -> str:
        return _FACT_LABELS.get(
            category,
            category.replace("_", " ").replace("-", " ").capitalize()
            + " evidence",
        )

    def readable(value: str) -> str:
        return value.replace("_", " ").replace("-", " ")

    def render_required(values: tuple[str, ...]) -> tuple[str, ...]:
        remaining = list(values)
        rendered: list[str] = []

        def composite(parts: tuple[str, ...], sentence: str) -> None:
            if all(part in remaining for part in parts):
                rendered.append(sentence)
                for part in parts:
                    remaining.remove(part)

        composite(
            ("collar_shape:pointed", "collar_size:small"),
            "Preserve the evidenced small pointed collar.",
        )
        composite(
            (
                "placket:continuous-to-bottom", "closure_type:pearl-buttons",
                "closure_state:closed",
            ),
            "Preserve the continuous button placket with pearl buttons, closed through the bottom.",
        )
        composite(
            ("sleeve_length:long", "sleeve_coverage:both", "cuff:present"),
            "Preserve both long sleeves and both cuffs.",
        )
        for code in remaining:
            category, value = code.split(":", 1)
            rendered.append(
                _REQUIRED_FACT_TEMPLATES.get(
                    code, f"{label(category)}: {readable(value)}.",
                )
            )
        return tuple(rendered)

    def render_forbidden(values: tuple[str, ...]) -> tuple[str, ...]:
        rendered: list[str] = []
        for code in values:
            category, value = code.split(":", 1)
            rendered.append(
                _FORBIDDEN_FACT_TEMPLATES.get(
                    code,
                    f"Do not use {label(category).lower()}: {readable(value)}.",
                )
            )
        return tuple(rendered)

    return prompt_builder.GarmentFacts(
        required=render_required(required), forbidden=render_forbidden(forbidden),
    )


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


class TimingEventLog:
    """Add local monotonic durations while preserving the sanitized event schema."""

    def __init__(self, path: Path) -> None:
        self._delegate = event_log.EventLog(path)
        self._starts: dict[tuple[object, ...], int] = {}
        self._lock = threading.Lock()

    def append(self, event: str, /, **fields: Any) -> dict[str, Any]:
        stem = event.removesuffix("_started").removesuffix("_finished")
        key = (
            stem, fields.get("record_id"), fields.get("target_id"),
            fields.get("attempt"), fields.get("phase"),
        )
        now = time.monotonic_ns()
        with self._lock:
            if event.endswith("_started"):
                self._starts[key] = now
            elif event.endswith("_finished") and "duration_ms" not in fields:
                started = self._starts.pop(key, None)
                if started is not None:
                    fields["duration_ms"] = max(0, (now - started) // 1_000_000)
        return self._delegate.append(event, **fields)


@contextmanager
def _timed_phase(
        events: object, name: str, phase: str, **identity: Any,
) -> Iterable[None]:
    append = getattr(events, "append", None)
    if not callable(append):
        raise TableSchedulerError("phase event boundary is unavailable")
    append(f"{name}_started", phase=phase, status="running", **identity)
    try:
        yield
    except BaseException:
        append(f"{name}_finished", phase=phase, status="failed", **identity)
        raise
    else:
        append(f"{name}_finished", phase=phase, status="success", **identity)


class ProductionRecordEventLog(TimingEventLog):
    """Enrich target events with bounded byte totals from resolved inputs."""

    def __init__(
            self, path: Path, *, adapter: "ProductionTableAdapter",
            context: RecordContext,
    ) -> None:
        super().__init__(path)
        self._adapter = adapter
        self._context = context

    def append(self, event: str, /, **fields: Any) -> dict[str, Any]:
        if event == "target_started" and "input_bytes" not in fields:
            target_id = fields.get("target_id")
            if not isinstance(target_id, str):
                raise TableSchedulerError("target event identity is invalid")
            state = task_state.load_state(
                Path(self._context.task_dir).resolve() / "manifest.json",
            )
            target = state["targets"][target_id]
            plan = prompt_builder.deserialize_plan(target["target_plan"])
            inputs = (
                self._adapter.image_path(
                    self._context.record_id, target_id, "target",
                ),
                *(self._adapter.image_path(
                    self._context.record_id, token, "source",
                ) for token in plan.reference_tokens),
            )
            fields["input_bytes"] = sum(path.stat().st_size for path in inputs)
        return super().append(event, **fields)


class RecordEventBase:
    """Instrument record-scoped Base persistence without changing transport."""

    def __init__(self, base: object, events: object, record_id: str) -> None:
        self._base = base
        self._events = events
        self._record_id = record_id

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)

    def upload_attachment(self, **kwargs: object) -> object:
        with _timed_phase(
            self._events, "upload", "upload", record_id=self._record_id,
        ):
            return self._base.upload_attachment(**kwargs)

    def update_record(self, **kwargs: object) -> object:
        with _timed_phase(
            self._events, "detail_update", "detail_update",
            record_id=self._record_id,
        ):
            return self._base.update_record(**kwargs)

    def get_record(self, **kwargs: object) -> object:
        with _timed_phase(
            self._events, "readback", "readback", record_id=self._record_id,
        ):
            return self._base.get_record(**kwargs)


class ProductionLarkService:
    """Route safe relative file transports to each owning task directory."""

    def __init__(self, *, run_dir: Path, executable: str | Path) -> None:
        self._run_dir = Path(run_dir).resolve()
        self._executable = str(executable)
        self._records: dict[str, Path] = {}
        self._root = self._client(self._run_dir)

    def _client(self, directory: Path) -> LarkBaseClient:
        resolved = Path(directory).resolve()
        try:
            resolved.relative_to(self._run_dir)
        except ValueError:
            raise TableSchedulerError("Lark task directory escaped the current run") from None
        return LarkBaseClient(task_dir=resolved, executable=self._executable)

    def register_record(self, record_id: str, generated_dir: Path) -> None:
        if record_id in self._records:
            raise PreflightError("record materialization contains duplicates")
        self._records[record_id] = Path(generated_dir).resolve()

    def resolve_base(self, base_url: str) -> dict:
        return self._root.resolve_base(base_url)

    def list_fields(self, **kwargs: object) -> dict:
        return self._root.list_fields(**kwargs)

    def create_field(self, **kwargs: object) -> dict:
        return self._root.create_field(**kwargs)

    def list_records_page(self, **kwargs: object) -> RecordPage:
        return self._root.list_records_page(**kwargs)

    def list_records(self, **kwargs: object) -> Path:
        return self._root.list_records(**kwargs)

    def download_attachment(self, **kwargs: object) -> Path:
        output = Path(kwargs.pop("output"))
        if not output.is_absolute():
            raise TableSchedulerError("materialized download path is not absolute")
        client = self._client(output.parent)
        return client.download_attachment(output=Path(output.name), **kwargs)

    def upload_attachment(self, **kwargs: object) -> dict:
        record_id = str(kwargs.get("record_id", ""))
        return self._record_client(record_id).upload_attachment(**kwargs)

    def update_record(self, **kwargs: object) -> dict:
        record_id = str(kwargs.get("record_id", ""))
        return self._record_client(record_id).update_record(**kwargs)

    def update_record_canonical(self, **kwargs: object) -> dict:
        record_id = str(kwargs.get("record_id", ""))
        return self._record_client(record_id).update_record_canonical(**kwargs)

    def get_record(self, **kwargs: object) -> dict:
        return self._root.get_record(**kwargs)

    def _record_client(self, record_id: str) -> LarkBaseClient:
        directory = self._records.get(record_id)
        if directory is None:
            raise TableSchedulerError("record Lark scope was not materialized")
        return self._client(directory)


def _object(value: Any, fields: frozenset[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != fields:
        raise TableSchedulerError(f"Ark {label} response has an invalid shape")
    return value


def _string_list(value: Any, label: str, *, allow_empty: bool) -> tuple[str, ...]:
    if (not isinstance(value, list) or (not allow_empty and not value)
            or not all(isinstance(item, str) and item.strip() for item in value)
            or len(set(value)) != len(value)):
        raise TableSchedulerError(f"Ark {label} response is invalid")
    return tuple(value)


def _strict_json(raw: str) -> Any:
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate field")
            result[key] = value
        return result

    try:
        return json.loads(raw, object_pairs_hook=unique)
    except (TypeError, ValueError):
        raise TableSchedulerError("Ark planning response was not strict JSON") from None


class ArkPlanner:
    """Create immutable target plans from typed Ark visual evidence."""

    def __init__(self, adapter: "ProductionTableAdapter", client: object) -> None:
        self._adapter = adapter
        self._client = client

    def plan_target(
            self, context: RecordContext, target_index: int, target_token: str,
    ) -> prompt_builder.TargetPlan:
        target = self._adapter.image_path(context.record_id, target_token, "target")
        sources = self._adapter.source_paths(context.record_id)
        checkpoint = lambda: self._adapter.planning_checkpoint(
            context, target_index, target_token,
        )
        with self._adapter.timed_phase(
            "classification", context.record_id, target_token,
        ):
            classification = self._classify(target, checkpoint)
        with self._adapter.timed_phase(
            "reference_selection", context.record_id, target_token,
        ):
            inventory = None
            instances: Sequence[str] = ()
            if classification == "infographic":
                inventory = infographic_text.settle_inventory(
                    target_token,
                    read=lambda token: self._read_inventory(token, target, checkpoint),
                    adjudicate=lambda token, first, second: self._adjudicate_inventory(
                        token, target, first, second, checkpoint,
                    ),
                )
                instances = inventory.garment_instances
            evidence, facts, detected_instances = self._source_evidence(
                sources, instances=instances, checkpoint=checkpoint,
            )
            if not instances:
                instances = detected_instances
            selection = reference_selector.select_references(
                evidence, classification=classification,
                garment_instances=(instances if classification == "infographic" else ()),
            )
            chosen = list(selection.selected)
            roles = list(selection.roles)
        if not 1 <= len(chosen) <= 9:
            raise TableSchedulerError("target planning requires one through nine references")
        return prompt_builder.TargetPlan(
            classification=classification,
            selected_references=tuple(
                prompt_builder.SelectedReference(item.token, role)
                for item, role in zip(chosen, roles, strict=True)
            ),
            garment_facts=facts,
            infographic_inventory=inventory,
            fifth_reference_reason=None,
            garment_instances=tuple(instances),
        )

    def _complete(
            self, *, system: str, user: str, images: Sequence[Path],
            checkpoint: object,
    ) -> Any:
        complete = getattr(self._adapter, "ark_complete", None)
        if not callable(complete):
            raise TableSchedulerError("shared Ark request gate is unavailable")
        try:
            raw = complete(
                system_prompt=system, user_prompt=user, images=tuple(images),
                checkpoint=checkpoint,
            )
        except (ark_vision_qc.ArkVisionError, PaidCallStopped):
            raise PlanningStopped("Ark planning transport stopped") from None
        return _strict_json(raw)

    def _classify(self, target: Path, checkpoint: object) -> str:
        value = _object(self._complete(
            system=(
                "Determine one target classification from visible content. Return "
                "strict JSON with schema_version and classification only. "
                "schema_version must be JSON integer 1, never a quoted string."
            ),
            user=(
                "Choose exactly one of: front, front three-quarter, side, back "
                "three-quarter, back, detail or flat lay, infographic. Return the "
                "same JSON types as this exact example: "
                '{"schema_version":1,"classification":"front"}'
            ),
            images=(target,),
            checkpoint=checkpoint,
        ), frozenset({"schema_version", "classification"}), "target classification")
        classification = value["classification"]
        if value["schema_version"] != 1 or classification not in _CLASSIFICATIONS:
            raise TableSchedulerError("Ark target classification response is invalid")
        return classification

    def _source_evidence(
            self, sources: tuple[tuple[str, Path], ...], *,
            instances: Sequence[str], checkpoint: object,
    ) -> tuple[
        tuple[reference_selector.SourceEvidence, ...],
        prompt_builder.GarmentFacts,
        tuple[str, ...],
    ]:
        tokens = [token for token, _path in sources]
        shape_example = {
            "schema_version": 1,
            "sources": [
                {
                    "token": token,
                    "angle": "front",
                    "roles": ["model"],
                    "information_score": 90,
                }
                for token in tokens
            ],
            "garment_facts": {
                "required": ["garment_type:dress"],
                "forbidden": ["sleeve_type:sleeveless", "length:maxi"],
            },
            "garment_instances": ["dress"],
        }
        value = _object(self._complete(
            system=(
                "Extract source garment evidence from visible content. Return strict "
                "JSON with exactly four top-level keys: schema_version, sources, "
                "garment_facts, and garment_instances. Each "
                "source item must have exactly token, angle, roles, and "
                "information_score. garment_facts must have exactly required and "
                "forbidden. Do not add keys or wrap the object. "
                "schema_version must be JSON integer 1, never a quoted string."
            ),
            user=(
                "Tokens in image order: " + json.dumps(tokens, separators=(",", ":"))
                + ". Each angle must be copied exactly from this closed list: "
                + json.dumps(sorted(_CLASSIFICATIONS), separators=(",", ":"))
                + ". Never invent angle aliases such as front-close, front close-up, "
                  "or close-up front. "
                + "Roles may include model, upper_construction, "
                  "collar_detail, closure_detail, sleeve_detail, waist_detail, "
                  "material_detail, trim_detail, full_outfit_flat_lay, skirt_hem, "
                  "size_chart, unusable, and instance:<literal>. Every source roles "
                  "value must be a non-empty JSON array containing at least one "
                  "non-empty unique role string. Never return roles: []. For an "
                  "information_score of 0, use roles: [\"size_chart\"] for a size "
                  "chart and roles: [\"unusable\"] for any other unusable, exact "
                  "duplicate, or same-view source that adds no garment structure. "
                + "Return garment_instances in visible dressing order using only: "
                + json.dumps(sorted(_INSTANCE_CODES), separators=(",", ":")) + ". "
                + "Each garment_facts value must be one concise lowercase "
                  "category:value code. Category and value may contain only ASCII "
                  "letters, digits, underscore, and hyphen; neither side may contain "
                  "spaces, prose, punctuation, or instructions. Use no more than 64 "
                  "unique codes total across required and forbidden. Every required "
                  "and forbidden item must strictly use category:value. Never return "
                  "bare shorthand values such as sleeveless, maxi_length, high_neck, "
                  "pockets, or v-neck; express each as a complete category:value code. "
                + "Required infographic instances: "
                + json.dumps(list(instances), ensure_ascii=False, separators=(",", ":"))
                + ". Set information_score to 0 for a size chart, unusable image, "
                  "exact duplicate, or same-view image that adds no visible garment "
                  "structure. Use a positive score only for usable new evidence"
                + ". The example demonstrates the required shape and JSON types, "
                  "not the evidence values. Inspect the supplied images and replace "
                  "the example angle, roles, score, facts, and "
                  "garment instances while preserving every opaque token in exact "
                  "input order. Exact output shape example: "
                + json.dumps(shape_example, separators=(",", ":"))
            ),
            images=tuple(path for _token, path in sources),
            checkpoint=checkpoint,
        ), frozenset({
            "schema_version", "sources", "garment_facts", "garment_instances",
        }), "source garment evidence")
        if value["schema_version"] != 1 or not isinstance(value["sources"], list):
            raise TableSchedulerError("Ark source garment evidence response is invalid")
        paths = dict(sources)
        evidence: list[reference_selector.SourceEvidence] = []
        returned: list[str] = []
        for raw in value["sources"]:
            item = _object(raw, frozenset({
                "token", "angle", "roles", "information_score",
            }), "source evidence item")
            token = item["token"]
            score = item["information_score"]
            roles = _string_list(item["roles"], "source roles", allow_empty=False)
            raw_angle = item["angle"]
            angle = (
                SOURCE_ANGLE_ALIASES.get(raw_angle, raw_angle)
                if isinstance(raw_angle, str) else raw_angle
            )
            if (token not in paths or angle not in _CLASSIFICATIONS
                    or not isinstance(score, int) or isinstance(score, bool)
                    or not 0 <= score <= 100):
                raise TableSchedulerError("Ark source evidence item is invalid")
            returned.append(token)
            evidence.append(reference_selector.SourceEvidence(
                token=token, path=paths[token], angle=angle,
                roles=frozenset(roles), information_score=score,
            ))
        if returned != tokens:
            raise TableSchedulerError("Ark source evidence changed attachment order")
        facts_value = _object(
            value["garment_facts"], frozenset({"required", "forbidden"}),
            "garment facts",
        )
        required_codes = _string_list(
                facts_value["required"], "required garment facts", allow_empty=True,
            )
        forbidden_codes = _string_list(
                facts_value["forbidden"], "forbidden garment facts", allow_empty=True,
            )
        facts = _bounded_garment_facts(required_codes, forbidden_codes)
        instance_codes = _string_list(
            value["garment_instances"], "garment instances", allow_empty=False,
        )
        if len(instance_codes) > 12 or any(code not in _INSTANCE_CODES for code in instance_codes):
            raise TableSchedulerError("Ark garment instances are not bounded codes")
        return tuple(evidence), facts, tuple(
            _INSTANCE_CODES[code] for code in instance_codes
        )

    def _read_inventory(
            self, target_token: str, target: Path, checkpoint: object,
    ) -> infographic_text.InventoryReading:
        value = self._inventory_response(
            target, "Read every literal text item, panel, and garment instance once.",
            checkpoint,
        )
        return infographic_text.InventoryReading(target_token=target_token, **value)

    def _adjudicate_inventory(
            self, target_token: str, target: Path,
            first: infographic_text.InventoryReading,
            second: infographic_text.InventoryReading, checkpoint: object,
    ) -> infographic_text.InventoryReading:
        evidence = json.dumps({
            "first": {
                "visible_text": first.visible_text, "panels": first.panels,
                "garment_instances": first.garment_instances,
            },
            "second": {
                "visible_text": second.visible_text, "panels": second.panels,
                "garment_instances": second.garment_instances,
            },
        }, ensure_ascii=False, separators=(",", ":"))
        value = self._inventory_response(
            target, "Adjudicate these two readings against the same image: " + evidence,
            checkpoint,
        )
        return infographic_text.InventoryReading(target_token=target_token, **value)

    def _inventory_response(
            self, target: Path, user: str, checkpoint: object,
    ) -> dict[str, tuple[str, ...]]:
        value = _object(self._complete(
            system=(
                "Return an exact infographic inventory as strict JSON with "
                "visible_text, panels, and garment_instances only."
            ), user=user, images=(target,), checkpoint=checkpoint,
        ), frozenset({"visible_text", "panels", "garment_instances"}), "inventory")
        return {
            key: _string_list(value[key], key, allow_empty=False)
            for key in ("visible_text", "panels", "garment_instances")
        }


class ArkQCAdapter:
    def __init__(self, adapter: "ProductionTableAdapter", client: object) -> None:
        self._adapter = adapter
        self._client = client

    def review(self, request: QCRequest) -> ark_vision_qc.QCReviewResult:
        if not isinstance(request, QCRequest):
            raise TableSchedulerError("QC request is invalid")
        images = self._adapter.qc_images(request)
        infographic = request.plan.classification == "infographic"
        inventory = request.plan.infographic_inventory
        user = (
            "Images are target, candidate, then ordered garment references. "
            "Review candidate alias " + json.dumps(request.candidate.name) + ". "
            + ("Settled infographic inventory: " + json.dumps(
                inventory.to_dict(), ensure_ascii=False, separators=(",", ":"),
            ) + ". " if inventory is not None else "All infographic gate fields must be null. ")
            + "Return the candidate field exactly as '"
            + request.candidate.name + "'."
        )
        adapter = self._adapter

        class RequestClient:
            def complete_json(
                    self, *, system_prompt: str, user_prompt: str,
                    images: Sequence[Path],
            ) -> str:
                return adapter.ark_complete(
                    system_prompt=system_prompt, user_prompt=user_prompt,
                    images=images, checkpoint=lambda: _qc_paid_checkpoint(request),
                )

        return ark_vision_qc.review_candidate(
            RequestClient(),
            system_prompt=(
                "You are the visual quality reviewer. Return exactly one JSON object. "
                + _qc_schema_contract()
            ),
            user_prompt=user,
            images=images,
            candidate=request.candidate.name,
            infographic=infographic,
        )

    def compare(self, request: ComparativeQCRequest) -> vision_qc.ComparativeReport:
        if not isinstance(request, ComparativeQCRequest):
            raise TableSchedulerError("comparative QC request is invalid")
        images = (
            self._adapter.image_path(request.context.record_id, request.target_token, "target"),
            *request.candidates,
            *(self._adapter.image_path(request.context.record_id, token, "source")
              for token in request.plan.reference_tokens),
        )
        raw = self._adapter.ark_complete(
            system_prompt=(
                "Compare all candidate aliases in one response. Return exactly schema_version, "
                "candidates, ranking, selected_alias. " + _qc_schema_contract() + " "
                "Rank garment_construction, color_material, garment_details, "
                "target_preservation, text_layout, then earlier alias attempt, lexicographically."
            ),
            user_prompt=(
                "Image order is target, candidates " + json.dumps(request.aliases) +
                ", then ordered references. Candidate fields must use only those opaque aliases. "
                "Settled inventory: " + json.dumps(
                    None if request.plan.infographic_inventory is None else
                    request.plan.infographic_inventory.to_dict(), ensure_ascii=False,
                    separators=(",", ":"),
                )
            ), images=images, checkpoint=lambda: self._comparative_checkpoint(request),
        )
        return vision_qc.parse_comparative_report(
            ark_vision_qc.normalize_comparative_report(raw), aliases=request.aliases,
            infographic=request.plan.classification == "infographic",
        )

    @staticmethod
    def _comparative_checkpoint(request: ComparativeQCRequest) -> None:
        try:
            state = task_state.load_state(Path(request.context.task_dir) / "manifest.json")
            target = state["targets"][request.target_token]
            cycle = task_state.current_attempt_cycle(
                state, request.target_index,
            )
            durable = {entry["attempt"]: entry for entry in cycle}
            supplied = tuple(zip(
                request.aliases, request.candidates, request.candidate_sha256, strict=True,
            ))
            valid = (state["record_id"] == request.context.record_id
                     and state["current_target"] == request.target_token
                     and target["status"] == "running" and target["attempts"] == 3
                     and bool(supplied)
                     and len({alias for alias, _path, _digest in supplied}) == len(supplied)
                     and all(
                         alias == f"candidate_{attempt}"
                         and attempt in durable
                         and path.name == durable[attempt]["artifact_name"]
                         and path.resolve() == (
                             Path(request.context.task_dir).resolve()
                             / "generated_images" / durable[attempt]["artifact_name"]
                         )
                         and path.is_file() and not path.is_symlink()
                         and _sha256_file(path) == digest
                         for alias, path, digest in supplied
                         for attempt in [int(alias.removeprefix("candidate_"))]
                     ))
        except Exception:
            valid = False
        if not valid:
            raise TableSchedulerError("comparative QC ownership changed")


class ProductionTableAdapter:
    def __init__(
            self, *, run_id: str, run_dir: Path, runs_root: Path,
            state_root: Path, base_service: ProductionLarkService,
            ark_client: object,
    ) -> None:
        self._run_id = run_id
        self._run_dir = Path(run_dir).resolve()
        self._runs_root = Path(runs_root).resolve()
        self._state_root = Path(state_root).resolve()
        self._base = base_service
        self._ark_client = ark_client
        self._scope: TableScope | None = None
        self._schema: TableSchema | None = None
        self._attachments: dict[str, dict[str, dict[str, Path]]] = {}
        self._table_events = TimingEventLog(self._run_dir / "events.ndjson")
        self._ark_gate: SharedArkGate | None = None

    def timed_phase(
            self, phase: str, record_id: str, target_id: str,
    ) -> Any:
        if phase not in {"classification", "reference_selection"}:
            raise TableSchedulerError("planning phase is invalid")
        return _timed_phase(
            self._table_events, phase, phase,
            record_id=record_id, target_id=target_id,
        )

    def bind_shared_ark(
            self, stop_signal: object, semaphore: threading.BoundedSemaphore,
    ) -> None:
        if self._ark_gate is not None:
            raise TableSchedulerError("shared Ark gate is already bound")
        self._ark_gate = SharedArkGate(
            self._ark_client, semaphore=semaphore, stop_signal=stop_signal,
        )

    def ark_complete(self, **kwargs: object) -> str:
        if self._ark_gate is None:
            raise TableSchedulerError("shared Ark gate is not bound")
        return self._ark_gate.complete_json(**kwargs)

    @property
    def ark_request_count(self) -> int:
        return 0 if self._ark_gate is None else self._ark_gate.request_count

    @staticmethod
    def planning_checkpoint(
            context: RecordContext, target_index: int, target_token: str,
    ) -> None:
        try:
            state = task_state.load_state(
                Path(context.task_dir).resolve() / "manifest.json",
            )
            valid = (
                state["record_id"] == context.record_id
                and state["target_tokens"][target_index] == target_token
                and state["record_error"] is None
                and state["targets"][target_token]["status"] == "pending"
                and state["targets"][target_token]["target_plan"] is None
            )
        except Exception:
            valid = False
        if not valid:
            raise TableSchedulerError("target planning ownership changed")

    def resolve_base(self, base_url: str, base: object) -> TableScope:
        parsed = urlsplit(base_url)
        query = parse_qs(parsed.query, keep_blank_values=True)
        parts = tuple(part for part in parsed.path.split("/") if part)
        if (parsed.scheme != "https" or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.fragment or len(parts) != 2 or parts[0] != "base"
                or _SAFE_ID.fullmatch(parts[1]) is None
                or set(query) != {"table", "view"}
                or any(len(query[name]) != 1 for name in ("table", "view"))
                or any(_SAFE_ID.fullmatch(query[name][0]) is None
                       for name in ("table", "view"))):
            raise PreflightError("input is not one direct exact Base table-view URL")
        response = base.resolve_base(base_url)
        if not isinstance(response, dict) or _contains_key(response, "record_id"):
            raise PreflightError("Base URL did not resolve to an exact table view")
        payload = response.get("data", response)
        if not isinstance(payload, dict):
            raise PreflightError("Base URL did not resolve to an exact table view")
        values = tuple(payload.get(name) for name in (
            "base_token", "table_id", "view_id",
        ))
        if not all(isinstance(value, str) and value for value in values):
            raise PreflightError("Base URL did not resolve to an exact table view")
        if values != (parts[1], query["table"][0], query["view"][0]):
            raise PreflightError("Base resolver identity did not match the direct URL")
        scope = TableScope(*values)
        self._scope = scope
        return scope

    def authenticate(self, scope: TableScope, base: object) -> None:
        if scope != self._scope or base is None:
            raise PreflightError("Base authentication scope changed")

    def load_schema(self, scope: TableScope, base: object) -> TableSchema:
        fields = self._all_fields(scope, base)
        if not any(field.name == "处理明细" for field in fields):
            if any(field.name == "处理明细" for field in self._all_fields(scope, base)):
                raise PreflightError("Base schema changed during detail-field preflight")
            base.create_field(
                app_token=scope.app_token, table_id=scope.table_id,
                definition=dict(_DETAIL_DEFINITION),
            )
            fields = self._all_fields(scope, base)
        schema = TableSchema(tuple(fields))
        self._schema = schema
        return schema

    def _all_fields(self, scope: TableScope, base: object) -> list[BaseField]:
        fields: list[BaseField] = []
        offset = 0
        while True:
            response = base.list_fields(
                app_token=scope.app_token, table_id=scope.table_id,
                limit=200, offset=offset,
            )
            items, has_more = _page_items(response, offset=offset)
            fields.extend(_base_field(item) for item in items)
            if not has_more:
                return fields
            if not items:
                raise PreflightError("Base field pagination did not advance")
            offset += len(items)

    def list_records(
            self, scope: TableScope, schema: TableSchema, *, retry_failed: bool,
            qc_mode: str, base: object, record_limit: int | None = None,
    ) -> Iterable[RecordContext]:
        del qc_mode
        if (record_limit is not None
                and (not isinstance(record_limit, int)
                     or isinstance(record_limit, bool) or record_limit <= 0)):
            raise PreflightError("record limit must be a positive integer")
        selected_status = "失败" if retry_failed else "未开始"
        offset = 0
        selected_records: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        field_ids = [schema.field(name).field_id for name in (
            "原图", "爆款图", "输出图", "任务状态", "处理明细",
        )]
        while True:
            output = Path(f"records-{offset}.ndjson")
            page = base.list_records_page(
                app_token=scope.app_token, table_id=scope.table_id,
                view_id=scope.view_id, field_ids=field_ids,
                filter_payload=None, output=output,
                limit=2000, offset=offset, retry_failed=retry_failed,
            )
            if not isinstance(page, RecordPage):
                raise PreflightError("Base record page summary is invalid")
            records = _read_records(page.path)
            if len(records) != page.records_count:
                raise PreflightError("Base record page count does not match its artifact")
            for record in records:
                record = _canonical_record(record)
                fields = record.get("fields")
                record_id = record.get("record_id")
                if (not isinstance(record_id, str)
                        or _SAFE_ID.fullmatch(record_id) is None
                        or record_id in seen_ids or not isinstance(fields, dict)):
                    raise PreflightError("Base record identity or fields are invalid")
                seen_ids.add(record_id)
                status = fields.get("任务状态") if isinstance(fields, dict) else None
                if status not in (["未开始"], ["失败"], ["成功"]):
                    raise PreflightError("Base record status is invalid")
                _attachments(fields.get("原图"))
                _attachments(fields.get("爆款图"))
                _outputs(fields.get("输出图"))
                if status == [selected_status]:
                    selected_records.append(record)
            if not page.has_more:
                break
            if page.records_count <= 0:
                raise PreflightError("Base record pagination did not advance")
            offset += page.records_count
        materialization_queue = (
            selected_records if record_limit is None
            else selected_records[:record_limit]
        )
        return tuple(
            self._materialize(
                scope, schema, record, retry_failed=retry_failed, base=base,
            )
            for record in materialization_queue
        )

    def _materialize(
            self, scope: TableScope, schema: TableSchema, record: dict[str, Any], *,
            retry_failed: bool, base: object,
    ) -> RecordContext:
        record_id = record.get("record_id")
        fields = record.get("fields")
        if (not isinstance(record_id, str) or _SAFE_ID.fullmatch(record_id) is None
                or not isinstance(fields, dict)):
            raise PreflightError("Base record identity or fields are invalid")
        sources = _attachments(fields.get("原图"))
        targets = _attachments(fields.get("爆款图"))
        outputs = _outputs(fields.get("输出图"))
        record_dir = self._run_dir / record_id
        generated = record_dir / "generated_images"
        source_dir = record_dir / "source_images"
        target_dir = record_dir / "target_images"
        for directory in (record_dir, generated, source_dir, target_dir):
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        manifest = record_dir / "manifest.json"
        state_path = task_state.bind_manifest(
            state_root=self._state_root, base_token=scope.app_token,
            table_id=scope.table_id, record_id=record_id,
            run_manifest=manifest,
        )
        started = _now()
        source_tokens = [item["file_token"] for item in sources]
        target_tokens = [item["file_token"] for item in targets]
        if not state_path.exists():
            state = (
                task_state.new_state(
                    record_id=record_id, run_id=self._run_id,
                    source_tokens=source_tokens, target_tokens=target_tokens,
                    started_at=started,
                )
                if sources and targets else task_state.new_record_error_state(
                    record_id=record_id, run_id=self._run_id,
                    source_tokens=source_tokens, target_tokens=target_tokens,
                    started_at=started,
                    code="missing-source" if not sources else "missing-target",
                    error="required attachment field is empty", updated_at=started,
                )
            )
            task_state.save_state(manifest, state)
        else:
            state = task_state.load_state(manifest)
            if not sources or not targets:
                task_state.reconcile_error(
                    state, source_tokens=source_tokens, target_tokens=target_tokens,
                    outputs=outputs, run_id=self._run_id, started_at=started,
                    code="missing-source" if not sources else "missing-target",
                    error="required attachment field is empty", updated_at=started,
                )
            else:
                task_state.reconcile(
                    state, source_tokens=source_tokens, target_tokens=target_tokens,
                    outputs=outputs, run_id=self._run_id, started_at=started,
                    updated_at=started,
                    resumable_artifacts=self._resumable_artifacts(state, generated),
                )
            if (retry_failed and sources and targets
                    and state["current_target"] is None):
                task_state.prepare_retry(state, updated_at=started)
            task_state.save_state(manifest, state)
        image_qc.build_empty_contact_sheet(
            record_dir / "output-contact-sheet.jpg", "no accepted outputs",
        )
        self._base.register_record(record_id, generated)
        paths = {"source": {}, "target": {}}
        self._attachments[record_id] = paths
        if sources and targets:
            try:
                self._download_set(
                    scope, record_id, sources, source_dir, "source", paths, base,
                )
                self._download_set(
                    scope, record_id, targets, target_dir, "target", paths, base,
                )
            except RecordMaterializationError as error:
                state = task_state.load_state(manifest)
                task_state.record_error(
                    state, code=error.code, error="attachment validation failed",
                    updated_at=_now(),
                )
                task_state.save_state(manifest, state)
        return RecordContext(
            task_dir=record_dir, record_id=record_id,
            target_indices=tuple(range(len(target_tokens))),
        )

    def _download_set(
            self, scope: TableScope, record_id: str,
            attachments: tuple[dict[str, str], ...], directory: Path,
            role: str, paths: dict[str, dict[str, Path]],
            base: object,
    ) -> None:
        for index, item in enumerate(attachments, start=1):
            token = item["file_token"]
            digest = hashlib.sha256(token.encode()).hexdigest()[:12]
            provisional = directory / f"{role}-{index:02d}-{digest}.png"
            with _timed_phase(
                self._table_events, "download", "download",
                record_id=record_id,
            ):
                base.download_attachment(
                    app_token=scope.app_token, table_id=scope.table_id,
                    record_id=record_id, token=token, output=provisional,
                )
                try:
                    if provisional.stat().st_size > image_qc.MAX_FILE_BYTES:
                        raise RecordMaterializationError(f"invalid-{role}")
                    info = image_qc.validate_decodable_raster(provisional)
                except image_qc.ImageQCError:
                    raise RecordMaterializationError(f"corrupt-{role}") from None
                try:
                    output = _canonicalize_download(provisional, info)
                    image_qc.validate_image(output)
                except RecordMaterializationError:
                    raise RecordMaterializationError(f"invalid-{role}") from None
                except image_qc.ImageQCError:
                    raise RecordMaterializationError(f"invalid-{role}") from None
            paths[role][token] = output

    def _resumable_artifacts(
            self, state: dict[str, Any], current_generated: Path,
    ) -> tuple[dict[str, str], ...]:
        result: list[dict[str, str]] = []
        record_id = state["record_id"]
        for target in state["targets"].values():
            for history in target["attempt_history"]:
                path = (
                    self._runs_root / history["run_id"] / record_id
                    / "generated_images" / history["artifact_name"]
                )
                if path.is_file() and not path.is_symlink():
                    current = current_generated / history["artifact_name"]
                    if not current.exists() and not current.is_symlink():
                        try:
                            os.link(path, current)
                        except OSError:
                            try:
                                shutil.copyfile(path, current)
                            except OSError:
                                continue
                    if (not current.is_file() or current.is_symlink()
                            or _sha256_file(current) != _sha256_file(path)):
                        continue
                    result.append({
                        "run_id": history["run_id"],
                        "artifact_name": history["artifact_name"],
                    })
        return tuple(result)

    def record_base_scope(
            self, context: RecordContext, scope: TableScope,
            schema: TableSchema,
    ) -> RecordBaseScope:
        tokens = frozenset(
            token for role in self._attachments[context.record_id].values()
            for token in role
        )
        return RecordBaseScope(
            table=scope, record_id=context.record_id,
            attachment_tokens=tokens,
            output_field_id=schema.field("输出图").field_id,
            status_field_id=schema.field("任务状态").field_id,
            detail_field_id=schema.field("处理明细").field_id,
            payload_root=context.task_dir / "generated_images",
        )

    def record_services(
            self, context: RecordContext, generator: object, qc: object,
            base: object, stop_signal: object, qc_mode: str,
    ) -> RecordServices:
        if self._scope is None or self._schema is None:
            raise TableSchedulerError("record services precede table preflight")
        events = ProductionRecordEventLog(
            context.task_dir / "events.ndjson", adapter=self, context=context,
        )
        factory = ProductionRecordServicesFactory(
            scope=self._scope, schema=self._schema,
            events_factory=lambda _current: events,
        )
        instrumented_base = RecordEventBase(base, events, context.record_id)
        return factory(
            context, generator, qc, instrumented_base, stop_signal, qc_mode,
        )

    def image_path(self, record_id: str, token: str, role: str) -> Path:
        try:
            return self._attachments[record_id][role][token]
        except KeyError:
            raise TableSchedulerError("attachment token was not materialized") from None

    def source_paths(self, record_id: str) -> tuple[tuple[str, Path], ...]:
        return tuple(self._attachments[record_id]["source"].items())

    def generation_images(self, request: object) -> tuple[Path, ...]:
        context = getattr(request, "context", None)
        target_token = getattr(request, "target_token", None)
        references = getattr(request, "reference_tokens", None)
        if (not isinstance(context, RecordContext) or not isinstance(target_token, str)
                or not isinstance(references, tuple)):
            raise TableSchedulerError("generation image request is invalid")
        return (
            self.image_path(context.record_id, target_token, "target"),
            *(self.image_path(context.record_id, token, "source") for token in references),
        )

    def artifact_path(
            self, context: RecordContext, history: dict[str, object],
    ) -> Path:
        run_id = history.get("run_id")
        name = history.get("artifact_name")
        if not isinstance(run_id, str) or not isinstance(name, str):
            raise TableSchedulerError("artifact identity is invalid")
        staged = (
            Path(context.task_dir).resolve() / "generated_images" / name
        )
        if staged.is_file() and not staged.is_symlink():
            return staged
        return self._runs_root / run_id / context.record_id / "generated_images" / name

    def qc_images(self, request: QCRequest) -> tuple[Path, ...]:
        return (
            self.image_path(request.context.record_id, request.target_token, "target"),
            request.candidate,
            *(self.image_path(request.context.record_id, token, "source")
              for token in request.plan.reference_tokens),
        )


def _page_items(
        response: object, *, offset: int = 0,
) -> tuple[list[dict[str, Any]], bool]:
    value = response.get("data", response) if isinstance(response, dict) else None
    if not isinstance(value, dict) or not isinstance(offset, int) or offset < 0:
        raise PreflightError("Base field page is invalid")
    item_keys = tuple(key for key in ("items", "fields") if key in value)
    if len(item_keys) != 1 or not isinstance(value[item_keys[0]], list):
        raise PreflightError("Base field page is invalid")
    items = value[item_keys[0]]
    if not all(isinstance(item, dict) for item in items):
        raise PreflightError("Base field page is invalid")
    if "has_more" in value:
        has_more = value["has_more"]
    elif "total" in value:
        total = value["total"]
        if (not isinstance(total, int) or isinstance(total, bool)
                or total < offset + len(items)):
            raise PreflightError("Base field page is invalid")
        has_more = offset + len(items) < total
    else:
        has_more = len(items) == 200
    if not isinstance(has_more, bool):
        raise PreflightError("Base field page is invalid")
    return items, has_more


def _contains_key(value: object, target: str) -> bool:
    if isinstance(value, dict):
        return target in value or any(
            _contains_key(item, target) for item in value.values()
        )
    if isinstance(value, list):
        return any(_contains_key(item, target) for item in value)
    return False


def _base_field(value: dict[str, Any]) -> BaseField:
    name = value.get("field_name", value.get("name"))
    field_id = value.get("field_id", value.get("id"))
    kind = value.get("type")
    if kind == "select" and value.get("multiple") is False:
        kind = "single_select"
    options_value = value.get("options", ())
    if isinstance(options_value, list):
        options = tuple(
            option.get("name") if isinstance(option, dict) else option
            for option in options_value
        )
    else:
        options = ()
    try:
        return BaseField(name, field_id, kind, options)
    except (PreflightError, TypeError):
        raise PreflightError("Base field definition is invalid") from None


def _read_records(path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            value = json.loads(line)
            if not isinstance(value, dict):
                raise ValueError
            records.append(value)
    except (OSError, UnicodeError, ValueError):
        raise PreflightError("Base record artifact is invalid") from None
    return records


_PROJECTED_RECORD_FIELDS = ("原图", "爆款图", "输出图", "任务状态", "处理明细")


def _canonical_record(record: dict[str, Any]) -> dict[str, Any]:
    if "fields" in record:
        return record
    expected = {"record_id", *_PROJECTED_RECORD_FIELDS}
    if set(record) != expected:
        raise PreflightError("Base record identity or fields are invalid")
    return {
        "record_id": record["record_id"],
        "fields": {name: record[name] for name in _PROJECTED_RECORD_FIELDS},
    }


def _attachments(value: Any) -> tuple[dict[str, str], ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise PreflightError("Base attachment field is invalid")
    result: list[dict[str, str]] = []
    for item in value:
        if not isinstance(item, dict):
            raise PreflightError("Base attachment field is invalid")
        token = item.get("file_token", item.get("token"))
        if not isinstance(token, str) or not token:
            raise PreflightError("Base attachment field is invalid")
        result.append({"file_token": token, "name": "opaque"})
    if len({item["file_token"] for item in result}) != len(result):
        raise PreflightError("Base attachment tokens are duplicated")
    return tuple(result)


def _outputs(value: Any) -> tuple[dict[str, str], ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise PreflightError("Base output field is invalid")
    result: list[dict[str, str]] = []
    for item in value:
        if not isinstance(item, dict):
            raise PreflightError("Base output field is invalid")
        token = item.get("file_token", item.get("token"))
        name = item.get("name")
        if (not isinstance(token, str) or not token
                or not isinstance(name, str) or Path(name).name != name):
            raise PreflightError("Base output field is invalid")
        result.append({"file_token": token, "name": name})
    return tuple(result)


def _terminal_worker(context: RecordContext, services: RecordServices) -> RecordResult:
    try:
        result = run_record(context, services)
    except Exception:
        setter = getattr(services.stop_signal, "set", None)
        if callable(setter):
            setter()
        result = RecordResult(context.record_id, "failed", 0)
    finalizer = services.finalizer
    terminal = getattr(finalizer, "terminalize_record", None)
    if not callable(terminal):
        raise TableSchedulerError("finalizer has no terminal record boundary")
    try:
        terminal(context, result.status)
    except Exception:
        setter = getattr(services.stop_signal, "set", None)
        if callable(setter):
            setter()
        raise
    return result


def _persist_metrics(
        run_dir: Path, *, record_concurrency: int,
        ark_request_count: int | None = None,
) -> dict[str, Any]:
    events: list[dict[str, Any]] = []
    for path in sorted(run_dir.rglob("events.ndjson")):
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                if line:
                    value = json.loads(line)
                    if not isinstance(value, dict):
                        raise ValueError
                    events.append(value)
        except (OSError, UnicodeError, ValueError):
            raise TableSchedulerError("event metrics could not be aggregated") from None
    metrics = {
        **event_log.summarize_events(events),
        "record_concurrency": record_concurrency,
    }
    if ark_request_count is not None:
        metrics["qc_calls"] = ark_request_count
        metrics["ark_calls"] = ark_request_count
    descriptor, name = tempfile.mkstemp(
        prefix=".metrics-", suffix=".json", dir=run_dir,
    )
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(metrics, stream, sort_keys=True, separators=(",", ":"))
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, run_dir / "metrics.json")
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
    return metrics


def execute(
        config: TableConfig, *, environ: Mapping[str, str] | None = None,
        version_info: Sequence[int] | None = None,
) -> TableResult:
    """Assemble and run the production scheduler for one documented invocation."""
    env = os.environ if environ is None else environ
    _require_python(sys.version_info if version_info is None else version_info)
    executable = _require_dependencies(env)
    run_id = _run_id()
    planned_runs_root = _directory_path_from_env(
        env, "OUTFIT_SWAP_RUNS_ROOT",
        Path.home() / ".codex" / "state" / "outfit-swap" / "runs",
    )
    ark = _make_ark_client(
        env,
        response_archive_dir=planned_runs_root / run_id / "ark-responses",
    )
    state_root = _directory_from_env(
        env, "OUTFIT_SWAP_STATE_ROOT",
        Path.home() / ".codex" / "state" / "outfit-swap" / "tables",
    )
    runs_root = _directory_from_env(
        env, "OUTFIT_SWAP_RUNS_ROOT",
        Path.home() / ".codex" / "state" / "outfit-swap" / "runs",
    )
    run_dir = runs_root / run_id
    run_dir.mkdir(mode=0o700)
    table_started = time.monotonic_ns()
    table_events = TimingEventLog(run_dir / "events.ndjson")
    table_events.append(
        "table_started", status="running",
        concurrency=config.record_concurrency,
    )
    result: TableResult | None = None
    adapter: ProductionTableAdapter | None = None
    try:
        doubao = _file_from_env(
            env, "OUTFIT_SWAP_DOUBAO_SCRIPT",
            str(Path.home() / ".codex" / "skills" / "image-gen-ark"
                / "doubao-imagegen" / "scripts" / "doubao_imagegen.py"),
        )
        base = ProductionLarkService(run_dir=run_dir, executable=executable)
        adapter = ProductionTableAdapter(
            run_id=run_id, run_dir=run_dir, runs_root=runs_root,
            state_root=state_root, base_service=base, ark_client=ark,
        )
        planner = ArkPlanner(adapter, ark)
        generator = SeedreamGeneratorAdapter(
            doubao_script=doubao, planner=planner,
            image_resolver=adapter.generation_images,
            artifact_resolver=adapter.artifact_path,
            approved_run_roots=(runs_root,),
        )
        runtime = TableRuntime(
            adapter=adapter, base=base, generator=generator,
            qc=ArkQCAdapter(adapter, ark), worker=_terminal_worker,
        )
        result = run_table(config, runtime)
    finally:
        scope = None if adapter is None else adapter._scope
        fields: dict[str, Any] = {
            "status": (
                "failed" if result is None
                else "stopped" if result.stopped
                else "failed" if result.failed else "success"
            ),
            "duration_ms": max(
                0, (time.monotonic_ns() - table_started) // 1_000_000,
            ),
        }
        if scope is not None:
            fields["table_id"] = scope.table_id
        table_events.append("table_finished", **fields)
        _persist_metrics(
            run_dir, record_concurrency=config.record_concurrency,
            ark_request_count=(None if adapter is None else adapter.ark_request_count),
        )
    if result is None:  # pragma: no cover - an exception above remains active.
        raise TableSchedulerError("table scheduler returned no result")
    return TableResult(
        selected=result.selected, succeeded=result.succeeded,
        failed=result.failed, stopped=result.stopped,
        metrics_path=str(run_dir / "metrics.json"),
    )
