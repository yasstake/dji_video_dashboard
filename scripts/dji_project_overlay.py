"""Add telemetry MOVs to a separate DJI Studio project snapshot (macOS)."""
import base64
import configparser
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import time
import uuid
import zlib


def uid():
    return base64.urlsafe_b64encode(uuid.uuid4().bytes).decode().rstrip('=')


def packed(value):
    return json.dumps(value, separators=(',', ':'), ensure_ascii=False).encode()


def checksum(data):
    return format(zlib.crc32(packed(data)), '08x')


def load_signed(path):
    record = json.loads(path.read_bytes())
    if record['signature_method'] != 'crc32' or checksum(record['data']) != record['signature']:
        raise ValueError(f'Unsupported signature or serialization: {path}')
    return record['data']


def save_signed(path, data):
    path.write_bytes(packed(dict(signature=checksum(data), signature_method='crc32', data=data)))
    load_signed(path)


def active_generation(project):
    root = project / 'nova/draft.proj'
    meta = configparser.ConfigParser()
    meta.read_string('[project]\n' + (root / 'project.meta').read_text())
    return root / str(meta.getint('project', 'generation'))


def run(*args):
    subprocess.run([str(x) for x in args], check=True)


def register_media(db, project, path):
    result = subprocess.check_output(['ffprobe', '-v', 'error', '-select_streams', 'v:0',
                                      '-show_streams', '-show_format', '-of', 'json', path])
    info = json.loads(result)
    stream = info['streams'][0]
    if not stream['pix_fmt'].startswith(('yuva', 'rgba', 'gbrap', 'bgra', 'argb')):
        raise ValueError(f'Expected alpha video: {path}')
    duration = round(float(stream['duration']) * 1000000)
    row = db.execute('select fileMD5 from mediaAssetInfo_v3 where path=?', (str(path),)).fetchone()
    if row:
        digest = row[0]
    else:
        # Studio's proprietary media fingerprint can differ from full-file MD5.
        # Use one consistent new key for the copied project's three references.
        md5 = hashlib.md5()
        with path.open('rb') as source:
            for block in iter(lambda: source.read(1024 * 1024), b''):
                md5.update(block)
        digest = md5.hexdigest()
        now = int(time.time() * 1000)
        stat = path.stat()
        values = (str(uuid.uuid4()), str(path), int(stat.st_birthtime * 1000), now, now,
                  stat.st_size, round(duration * .03), 65536, 0, 0, 1, stream['width'],
                  stream['height'], 0, digest, 0, '', info['format'].get('tags', {}).get('encoder', ''),
                  -1, 0, 0, '', b'[]', None)
        columns = ('id,path,createTime,importTime,editorTime,size,duration,fileType,isFavorite,'
                   'cutBegin,cutLength,width,height,isCloseAgency,fileMD5,isQuickCut,panoramaAdjustedJson,'
                   'deviceName,fileMetaType,viewingMode,isLoopVideo,groupId,listLoopVideo,loopSubTfInfos')
        db.execute(f'insert into mediaAssetInfo_v3 ({columns}) values ({",".join("?" for _ in values)})', values)
    bookmark = project / 'bookmark' / (digest + '.bookmark')
    if not bookmark.exists():
        swift = ('import Foundation\nlet a=CommandLine.arguments\n'
                 'let data=try URL(fileURLWithPath:a[1]).bookmarkData(options: [], '
                 'includingResourceValuesForKeys:nil, relativeTo:nil)\n'
                 'try data.write(to:URL(fileURLWithPath:a[2]))')
        run('swift', '-e', swift, str(path), str(bookmark))
    return dict(__type__='Asset', id=uid(), type=1, locator=str(path), duration_us=duration,
                width=stream['width'], height=stream['height'], checksum_method='md5',
                checksum=digest, name=path.name, ref_nodes=[])


def build(project, args):
    generation = active_generation(project)
    path = generation / 'draft.json'
    data = load_signed(path)
    nodes = data['nodes']
    index = {n['id']: n for n in nodes}
    draft = next(n for n in nodes if n['__type__'] == 'Draft')
    tracks = [index[k] for k in draft['tracks']]
    source = next((t for t in tracks if t.get('type') == 1 and t.get('index', 0) == 0), None)
    if source is None:
        raise ValueError('主映像トラックがありません')
    for t in tracks:
        for entry in t.get('clips', []):
            asset = index.get(index[entry['id']].get('resource_asset'), {})
            if '_overlay' in Path(asset.get('locator', '')).stem.lower() and t != source:
                raise ValueError('既存のオーバーレイを検出しました。重複を避けるため元のプロジェクトを指定してください。')
    new_index = max(t.get('index', 0) for t in tracks) + 1
    track = dict(__type__='Track', id=uid(), parent_id=draft['id'], index=new_index, type=1, volume=1.0, clips=[])
    assets = {}
    skipped = set()
    render_dir = args.media_dir
    with sqlite3.connect(project / 'proj.db') as db:
        for entry in source['clips']:
            clip = index[entry['id']]
            if clip['__type__'] not in ('VideoClip', 'PanoramaVideo'):
                print('Skip non-video:', clip['__type__'], flush=True)
                continue
            video = Path(index[clip['resource_asset']]['locator']).resolve(strict=True)
            key = hashlib.sha256(os.fsencode(video)).hexdigest()[:16]
            mov = render_dir / (video.stem + '_' + key + '_overlay.mov')
            if video in skipped:
                continue
            if mov not in assets:
                command = [args.python, args.renderer, args.config, '--video', video, '--output', mov]
                if args.gpx:
                    command.extend(['--gpx', args.gpx])
                result = subprocess.run(command, capture_output=True, text=True)
                if result.returncode:
                    detail = result.stderr + result.stdout
                    if ('動画にGPSデータがありません' in detail or
                            ('動画にGPSが無く' in detail and '外のためスキップ' in detail)):
                        print(f'GPS記録なし、この区間は計器なし: {video.name}', flush=True)
                        skipped.add(video)
                        continue
                    raise RuntimeError(detail)
                assets[mov] = register_media(db, project, mov)
            asset = assets[mov]
            offset = next(index[f['v']] for f in clip['filters'] if f['k']=='SourceRangeFilter')
            start, end = entry.get('s', 0), entry['e']
            source_start = offset['source_range'][0]
            if offset.get('speed', 1) != 1 or source_start + end-start > asset['duration_us']:
                raise ValueError(f'Unsupported speed or insufficient overlay duration: {video}')
            cid = uid()
            asset['ref_nodes'].append(cid)
            filters = []
            for kind, fields in [('AudioBasicFilter', dict(volume=1.0)),
                                 ('SourceRangeFilter', dict(source_range=[source_start, source_start+end-start], speed=1.0)),
                                 ('TransformFilter', dict(scale_x=1.0, scale_y=1.0))]:
                fid = uid()
                nodes.append(dict(__type__=kind, id=fid, parent_id=cid, layer=-1, local_range=[0, 0], **fields))
                filters.append(dict(k=kind, v=fid))
            nodes.append(dict(__type__='VideoClip', id=cid, parent_id=track['id'], resource_asset=asset['id'],
                              time_range=[start, end], filters=filters, media_cate=4))
            track['clips'].append(dict(entry, id=cid))
            print(f'{start/1e6:9.3f} .. {end/1e6:9.3f}  {mov.name}', flush=True)
    if not track['clips']:
        raise ValueError('計器を作成できる映像がありません。撮影時間に対応するGPXを指定してください。')
    nodes.extend(assets.values())
    nodes.append(track)
    draft['tracks'].append(track['id'])
    draft['assets'].extend(a['id'] for a in assets.values())
    manifest_path = generation / 'manifest.json'
    manifest = load_signed(manifest_path)
    draft['persistent_id'] = manifest['project_id'] = uid()
    manifest['meta']['modify_time_ms'] = int(time.time() * 1000)
    save_signed(path, data)
    save_signed(manifest_path, manifest)
