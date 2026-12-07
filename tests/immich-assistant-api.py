#!/usr/bin/env python3
"""What the assistant's photo tool relies on in Immich's API, checked against
the OpenAPI document the running image serves (`/api/spec.json`).

config/openclaw/plugins/immich and scripts/openclaw-immich-key.py call these
operations, with these permissions, and read these fields. Immich deprecates
before it removes, so a deprecated one fails too: that is the bump to move the
plugin on, while it still works.

  immich-assistant-api.py < spec.json       "ok|no <message>" lines
"""

import json
import sys

# (method, path): (API-key permission, query parameters)
OPERATIONS = {
    ("post", "/search/metadata"): ("asset.read", []),
    ("get", "/albums"): ("album.read", ["assetId"]),
    ("get", "/assets/{id}/thumbnail"): ("asset.view", ["size"]),
    ("get", "/users/me"): ("user.read", []),
}
FIELDS = {
    "MetadataSearchDto": ["filter", "withExif", "withPeople", "size", "cursor"],
    "SearchFilter": ["takenAt", "type", "visibility"],
    "DateFilter": ["gte", "lt"],
    "EnumFilterAssetType": ["eq"],
    "EnumFilterAssetVisibility": ["eq"],
    "SearchResponseDto": ["assets"],
    "SearchAssetResponseDto": ["items", "nextCursor"],
    "AssetResponseDto": [
        "id",
        "localDateTime",
        "isFavorite",
        "originalFileName",
        "originalMimeType",
        "exifInfo",
        "people",
    ],
    "ExifResponseDto": ["city", "state", "country", "rating", "make"],
    "PersonResponseDto": ["name", "isHidden"],
    "AlbumResponseDto": ["albumName"],
    "UserAdminResponseDto": ["email"],
}
ENUMS = {
    "AssetMediaSize": ["preview"],
    "AssetTypeEnum": ["IMAGE"],
    "AssetVisibility": ["timeline"],
}


def deprecated(node):
    return node.get("deprecated") is True or node.get("x-immich-state") == "Deprecated"


def findings(spec):
    paths = spec.get("paths", {})
    schemas = spec.get("components", {}).get("schemas", {})
    for (method, path), (permission, parameters) in OPERATIONS.items():
        operation = paths.get(path, {}).get(method)
        if operation is None:
            yield f"{method.upper()} {path} is gone"
            continue
        if deprecated(operation):
            yield f"{method.upper()} {path} is deprecated"
        if operation.get("x-immich-permission") != permission:
            yield f"{method.upper()} {path} now needs {operation.get('x-immich-permission')}, not {permission}"
        names = {parameter.get("name"): parameter for parameter in operation.get("parameters", [])}
        for name in parameters:
            if name not in names:
                yield f"{method.upper()} {path} no longer takes {name}"
            elif deprecated(names[name]):
                yield f"{method.upper()} {path}: {name} is deprecated"
    for schema, properties in FIELDS.items():
        known = schemas.get(schema, {}).get("properties")
        if known is None:
            yield f"schema {schema} is gone"
            continue
        for name in properties:
            if name not in known:
                yield f"{schema}.{name} is gone"
            elif deprecated(known[name]):
                yield f"{schema}.{name} is deprecated"
    for schema, values in ENUMS.items():
        missing = set(values) - set(schemas.get(schema, {}).get("enum", []))
        if missing:
            yield f"{schema} no longer has {', '.join(sorted(missing))}"


def main():
    try:
        spec = json.load(sys.stdin)
    except json.JSONDecodeError as error:
        print(f"no immich: /api/spec.json is not JSON: {error}")
        return
    problems = list(findings(spec))
    for problem in problems:
        print(f"no immich assistant API: {problem} (config/openclaw/plugins/immich)")
    if not problems:
        print(f"ok immich: the {len(OPERATIONS)} operations the assistant's photo tool calls are there, not deprecated")


if __name__ == "__main__":
    main()
