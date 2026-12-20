from __future__ import annotations

import argparse
import json
import logging
import os
import re
from pathlib import Path

from .core import normalize_data_id
from .cover import valid_cover
from .sites import IAiShortVideoSite, create_sites

LOG = logging.getLogger('HGXZ')
PATTERN = re.compile(r'\[([A-Za-z0-9_]+)-([A-Za-z0-9_-]+)\]$')


def rebuild(root: Path, sites: list[IAiShortVideoSite]) -> dict:
    by_name: dict[str, IAiShortVideoSite] = {}
    for site in sites:
        site.refresh()
        by_name[site.name] = site
    result = {'checked': 0, 'rebuilt': 0, 'valid': 0, 'failed': 0}
    LOG.info('开始重建封面: %s', root)
    for nfo in sorted(root.rglob('tvshow.nfo')):
        album_dir = nfo.parent
        match = PATTERN.search(album_dir.name)
        if not match:
            continue
        site = by_name.get(match.group(1))
        if site is None:
            LOG.warning('未知站点目录，跳过: %s', album_dir.name)
            continue
        result['checked'] += 1
        poster = album_dir / 'poster.jpg'
        if valid_cover(poster):
            result['valid'] += 1
            continue
        album_id = normalize_data_id(match.group(2))
        try:
            source = site.save_cover(album_id, poster)
            result['rebuilt'] += 1
            LOG.info('rebuilt album=%s dir=%s source=%s', album_id,
                     album_dir.name, source)
        except Exception as exc:
            result['failed'] += 1
            LOG.error('failed album=%s dir=%s error=%s', album_id, album_dir.name, exc)
    LOG.info('封面重建完成: %s', result)
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', default='/config/config.json')
    args = parser.parse_args()
    config = json.loads(Path(args.config).read_text(encoding='utf-8'))
    logging.basicConfig(
        level=getattr(logging, os.environ.get('LOG_LEVEL', 'INFO').upper(), logging.INFO),
        format='%(asctime)s %(levelname)s %(message)s')
    result = rebuild(Path(config['download']['root']), create_sites())
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result['failed'] == 0 else 1


if __name__ == '__main__':
    raise SystemExit(main())
