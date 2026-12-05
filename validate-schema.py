#!/usr/bin/env python3
#
# Validate JSON profiles against schema.json, the format read by
# `gprof2dot -f json`.
#
# Usage: uv run ./validate-schema.py profile.json...
#
# Needs the third-party jsonschema package (in the dev dependency group),
# unlike gprof2dot itself.

import json
import sys
from pathlib import Path

import jsonschema


def main():
    schema_path = Path(__file__).resolve().parent / 'schema.json'
    schema = json.loads(schema_path.read_text(encoding='utf-8'))
    validator = jsonschema.Draft7Validator(schema)
    status = 0
    for arg in sys.argv[1:]:
        with open(arg, encoding='utf-8-sig') as fp:
            instance = json.load(fp)
        errors = sorted(
            validator.iter_errors(instance),
            key=lambda e: [str(p) for p in e.absolute_path],
        )
        for error in errors:
            path = '/'.join(str(p) for p in error.absolute_path)
            print('%s: /%s: %s' % (arg, path, error.message), file=sys.stderr)
        if errors:
            status = 1
        else:
            print('%s: ok' % arg)
    return status


if __name__ == '__main__':
    sys.exit(main())
