"""Hash-bound single-mouse taxonomy; inspect pickle as data, never execute it."""

import json
import pickletools
import zipfile
from pathlib import Path

from .clip_export import _sha256
from .domain import DomainError


def single_mouse_taxonomy(input_files):
    metadata = next((f for f in input_files if f["name"] == "metadata.json"), None)
    if metadata is None or _sha256(metadata["path"]) != metadata["sha256"]:
        raise DomainError("缺少可校验的来源metadata，不能补写class_id。", "OUTPUT_CLASS_SOURCE_MISSING")
    source = json.loads(Path(metadata["path"]).read_text(encoding="utf-8-sig"))
    model = Path(source.get("model", ""))
    if not model.is_file() or not source.get("model_sha256") or _sha256(model) != source["model_sha256"]:
        raise DomainError(
            "源tracks未存class_id，且无法核验原权重类别定义；未默认填0。", "OUTPUT_CLASS_SOURCE_MISSING"
        )
    try:
        with zipfile.ZipFile(model) as archive:
            members = [n for n in archive.namelist() if n.endswith("/data.pkl")]
            if len(members) != 1:
                raise ValueError("ambiguous checkpoint metadata")
            operations = list(pickletools.genops(archive.read(members[0])))
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
        raise DomainError(
            "无法静态核验权重类别元数据，不执行pickle加载。", "OUTPUT_CLASS_SOURCE_MISSING"
        ) from exc
    memo = {"BINPUT", "LONG_BINPUT", "MEMOIZE"}
    mappings, class_counts = [], []
    for index, (_, argument, position) in enumerate(operations):
        if argument not in ("names", "nc"):
            continue
        values = [(o.name, a) for o, a, _ in operations[index + 1 : index + 10] if o.name not in memo]
        if argument == "nc" and values and type(values[0][1]) is int:
            class_counts.append(values[0][1])
        if (
            argument == "names"
            and len(values) >= 4
            and values[0][0] == "EMPTY_DICT"
            and type(values[1][1]) is int
            and values[1][1] == 0
            and values[2][1] == "mouse"
            and values[3][0] == "SETITEM"
        ):
            mappings.append(position)
    if len(mappings) != 1 or not class_counts or set(class_counts) != {1}:
        raise DomainError(
            "权重未明确且唯一声明0=mouse、nc=1，不能推定缺失类别。", "OUTPUT_CLASS_SOURCE_MISSING"
        )
    return {
        "class_id": 0,
        "class_name": "mouse",
        "assignment_origin": "hash_bound_single_class_taxonomy_normalization",
        "observed_in_source_tracks": False,
        "source_metadata_path": str(Path(metadata["path"]).resolve()),
        "source_metadata_sha256": metadata["sha256"],
        "source_model_path": str(model.resolve()),
        "source_model_sha256": source["model_sha256"],
        "checkpoint_member": members[0],
        "names_opcode_offset": mappings[0],
        "inspection_method": "static_pickle_opcodes_no_deserialization_or_execution",
    }
