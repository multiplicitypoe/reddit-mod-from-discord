"""Pin the post criteria from a reviewed Devvit checkout. No runtime network access."""
import argparse
import json
from pathlib import Path
import subprocess

DEST = Path(__file__).resolve().parents[1] / 'src/reddit_mod_from_discord/discord_ui/post_criteria.json'


def sync(source, write=False):
    def git(*args):
        return subprocess.check_output(['git', '-C', source, *args])

    revision = git('rev-parse', 'HEAD').decode().strip()
    raw = git('show', revision + ':src/postCriteria.json')
    if raw != (Path(source) / 'src/postCriteria.json').read_bytes():
        raise SystemExit('Commit the criteria first.')
    criteria = json.loads(raw)
    if not isinstance(criteria, dict) or not all(isinstance(s, str) and s.strip() for s in criteria.values()):
        raise SystemExit('Expected named, nonempty criteria.')
    if write:
        DEST.write_text(json.dumps(dict(revision=revision, criteria=criteria), indent=2) + '\n')
    elif json.loads(DEST.read_text())['criteria'] != criteria:
        raise SystemExit('Post criteria differ. Review the changes before running with --write.')
    print('Post criteria match', revision)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('checkout')
    parser.add_argument('--write', action='store_true')
    args = parser.parse_args()
    sync(args.checkout, args.write)
