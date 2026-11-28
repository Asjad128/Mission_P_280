from pathlib import Path
import re
import sys

DEFAULT = Path('h2videopacketsender_MF.py')
sender = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT

if not sender.is_file():
    raise SystemExit(f'ERROR: Sender file not found: {sender}')

source = sender.read_text(encoding='utf-8')
updated = source

# Match the option/value pairs regardless of indentation or whether each pair
# is on one line or split across lines in the FFmpeg argument list.
patterns = {
    'profile': re.compile(r'"-profile:v"\s*,\s*"baseline"\s*,?'),
    'level': re.compile(r'"-level:v"\s*,\s*"3\.0"\s*,?'),
}
removed = {}
for name, pattern in patterns.items():
    updated, count = pattern.subn('', updated, count=1)
    removed[name] = count

if not removed['profile']:
    if '"-profile:v"' not in source:
        raise SystemExit('ERROR: No -profile:v option found. No changes made.')
    raise SystemExit('ERROR: A -profile:v option exists, but its value is not the expected "baseline". No changes made.')

out = sender.with_name(sender.stem + '_fixed.py')
if out.exists():
    raise SystemExit(f'ERROR: Output already exists; refusing to overwrite: {out}')

# Keep the source file untouched and validate Python syntax before writing.
compile(updated, str(out), 'exec')
out.write_text(updated, encoding='utf-8', newline='\n')

print(f'Created: {out}')
print('Removed unsupported -profile:v baseline option.')
if removed['level']:
    print('Also removed -level:v 3.0.')
else:
    print('No matching -level:v 3.0 option was present; it was left unchanged.')
print('Original sender was not modified. Python syntax check passed.')
