"""Conservative container-specific metadata inventory and staged cleanup.

Not a complete container privacy classifier. Do not touch source/live files.
RIFF/FORM scrubbing only removes explicitly recognized non-audio chunks,
preserving structural chunk bytes and size/alignment; ambiguous layouts block.
"""
from pathlib import Path
from mutagen.apev2 import APEv2,APENoHeaderError
from mutagen.flac import FLAC
from . import tag_adapter as legacy, container_privacy as privacy

VENDOR='unspecified'
WAVE_KEEP={b'fmt ',b'data',b'fact',b'id3 ',b'ID3 '}
# Pro Tools RIFF/WAVE-only extensions: material ID, creation/media info,
# editing region and proprietary analysis data. They are not the WAVE
# playback sample chunk. Remove only on private metadata stages; the
# original digest, stream parameters, decoded samples and packet hashes
# must still verify. Never generalize this to unknown vendor chunks or
# LIST/wavl (which can contain samples).
# https://fileformats.org/audio/uncompressed/wav/riff/metadata-chunks/
WAVE_PRO_TOOLS_REMOVE={b'umid',b'minf',b'regn',b'DGDA'}
WAVE_REMOVE={b'bext',b'iXML',b'axml',b'aXML',b'cart',b'CART',b'JUNK',b'PAD ',b'DISP',b'IDIT',
             b'_PMX',b'XMP ',b'EXIF',b'exif'}|WAVE_PRO_TOOLS_REMOVE
AIFF_KEEP={b'COMM',b'SSND',b'FVER',b'ID3 ',b'id3 '}
AIFF_REMOVE={b'NAME',b'AUTH',b'(c) ',b'ANNO',b'COMT',b'APPL',b'JUNK',b'PAD ',b'XMP ',b'_PMX'}
FLAC_KEEP={0,1,3,4,5,6}


def chunk_layout(path,wave,*,evidence=None):
    order='little' if wave else 'big'
    keep=WAVE_KEEP if wave else AIFF_KEEP
    remove=WAVE_REMOVE if wave else AIFF_REMOVE
    filesize=Path(path).stat().st_size
    rows=[];blocked=[];seen={}
    with Path(path).open('rb') as stream:
        header=stream.read(12)
        if (len(header)!=12 or header[:4]!=(b'RIFF' if wave else b'FORM') or
                header[8:12] not in ((b'WAVE',) if wave else (b'AIFF',b'AIFC'))):
            return [],['Unsupported RIFF/FORM header or file type'],order
        declared=int.from_bytes(header[4:8],order)+8
        mismatch=declared!=filesize
        if mismatch:
            if evidence is not None:
                evidence.update(container=header[8:12].decode('ascii'),declared_bytes=declared,
                                actual_bytes=filesize,delta_bytes=filesize-declared)
            if header[8:12]!=b'AIFF' or declared%2!=1 or filesize!=declared+1:
                return [],['Container length in the header differs from the file size'],order
        # Only a removable final APPL may end at the odd declared boundary.
        # Require its physical zero pad before permitting staged cleanup.
        aligned=False
        offset=12
        while offset<filesize:
            stream.seek(offset);h=stream.read(8)
            if len(h)!=8:return [],['Truncated container chunk'],order
            kind=h[:4];size=int.from_bytes(h[4:],order);end=offset+8+size+(size%2)
            if end>filesize:return [],['Container chunk exceeds file boundaries'],order
            seen[kind]=seen.get(kind,0)+1
            discard=kind in remove
            if wave and kind==b'LIST':
                # LIST/wavl may include actual audio. Never discard unknown LIST subtypes.
                discard=size>=4 and stream.read(4) in (b'INFO',b'adtl')
            if not discard and kind not in keep:
                # No raw identifiers or chunk names exported to logs/UI.
                blocked.append('Unrecognized or structural container chunk')
            pad=False
            if size%2:
                stream.seek(end-1);pad=stream.read(1)!=b'\0'
            if mismatch and end==filesize:
                if kind!=b'APPL' or size%2!=1 or end-1!=declared:
                    return [],['Extra byte does not align with a final odd-length AIFF APPL chunk'],order
                if pad:
                    return [],['Expected a zero padding byte after the final AIFF APPL chunk'],order
                aligned=True
            rows.append((offset,end,discard,pad))
            offset=end
        core=(b'fmt ',b'data') if wave else (b'COMM',b'SSND')
        singleton=b'fact' if wave else b'FVER'
        if (any(seen.get(k)!=1 for k in core) or seen.get(singleton,0)>1
                or seen.get(b'ID3 ',0)+seen.get(b'id3 ',0)>1):
            blocked.append('Missing or competing structural/tag chunks')
    if mismatch and not aligned:
        return [],['Unexplained byte after the declared AIFF boundary'],order
    if aligned and not blocked and evidence is not None:
        evidence['final_appl_pad']=True
    return rows,sorted(set(blocked)),order


def secondary_ape(path):
    try:return APEv2(path)
    except APENoHeaderError:return None


def flac_layout(path, *, clean=False):
    """Inspect native FLAC metadata headers without loading block payloads."""
    dirty=0;blocked=[];legacy_id3=False
    size=Path(path).stat().st_size
    with Path(path).open('r+b' if clean else 'rb') as stream:
        header=stream.read(10)
        if header[:3]==b'ID3':
            if len(header)!=10 or any(v&128 for v in header[6:10]):
                return 0,False,['Invalid leading FLAC tag']
            offset=0
            for v in header[6:10]:offset=(offset<<7)|v
            offset+=10+(10 if header[3]==4 and header[5]&16 else 0)
            stream.seek(offset);legacy_id3=True
        else:stream.seek(0)
        if stream.read(4)!=b'fLaC':return 0,False,['Unsupported native FLAC layout']
        seen=set()
        last=False
        while not last:
            block=stream.read(4)
            if len(block)!=4:return dirty,legacy_id3,['Truncated FLAC metadata']
            typ=block[0]&127;last=bool(block[0]&128);length=int.from_bytes(block[1:],'big')
            end=stream.tell()+length
            if end>size or typ==127:return dirty,legacy_id3,['Invalid FLAC block boundaries']
            # STREAMINFO belongs first. Seek points, comments and cues each
            # have a single owner. Never collapse competing blocks on save.
            if (not seen and typ!=0) or (typ==0 and length!=34) or (typ in (0,3,4,5) and typ in seen):
                return dirty,legacy_id3,['Missing, malformed or competing FLAC metadata blocks']
            seen.add(typ)
            if typ==2 and length<4:
                return dirty,legacy_id3,['Truncated FLAC application identifier']
            if typ not in FLAC_KEEP:dirty+=1
            if typ==1:
                # FLAC padding must not carry arbitrary private payload.
                nonzero=False;remaining=length
                while remaining:
                    data=stream.read(min(65536,remaining));remaining-=len(data)
                    if not data:return dirty,legacy_id3,['Truncated FLAC padding']
                    if any(data):nonzero=True
                dirty+=int(nonzero)
            else:stream.seek(end)
        if stream.tell()>=size:
            return dirty,legacy_id3,['FLAC audio payload missing']
        try:
            start=privacy.flac_trailer(stream,stream.tell(),size)
        except privacy.LayoutError as exc:
            return dirty,legacy_id3,[str(exc)]
        if start is not None:
            dirty+=1
            if clean:
                stream.truncate(start)
                size=start
        if size>=128:
            stream.seek(-128,2)
            legacy_id3|=stream.read(3)==b'TAG'
    return dirty,legacy_id3,blocked


def inspect(path,audio,family):
    result={'removable':0,'blocked':[],'coverage':'Supported tag inventory only; other container structures not fully classified'}
    if isinstance(audio,(legacy.WAVE,legacy.AIFF)):
        rows,blocked,_=chunk_layout(path,isinstance(audio,legacy.WAVE),evidence=result)
        result.update(removable=sum(discard or pad for _,_,discard,pad in rows),blocked=blocked,
                      coverage='Known non-audio RIFF/FORM chunks and padding; unfamiliar layouts refused')
    elif isinstance(audio,FLAC):
        dirty,old,blocked=flac_layout(path)
        result.update(removable=dirty+int(old),blocked=blocked,
                      coverage='Native FLAC application/reserved blocks, padding and secondary ID3 and validated APEv2 trailers. Seek tables and cue sheets retained')
    elif isinstance(audio,legacy.MP3):
        if secondary_ape(path) is not None:result['removable']+=1
        result['coverage']='ID3v2, legacy ID3v1 and secondary APEv2; encoder/audio framing is not classified'
    elif family=='mp4':
        result['coverage']='MP4 tags, Nero lists and supported QuickTime text chapters. Staged cleanup blanks titles and preserves timing'
        try:result['removable'],result['chapter_timing']=privacy.mp4_inventory(path,audio)
        except privacy.LayoutError as exc:result['blocked'].append(str(exc))
    tags=audio.tags
    if family=='vorbis' and tags is not None and hasattr(tags,'vendor') and tags.vendor!=VENDOR:
        result['removable']+=1
    return result


def require_supported(report):
    if report.get('blocked'):
        raise legacy.TagAdapterError('Container metadata needs manual resolution: '+report['blocked'][0])


def scrub_chunks(path,wave):
    rows,blocked,order=chunk_layout(path,wave)
    require_supported({'blocked':blocked})
    if not any(discard or pad for _,_,discard,pad in rows):return
    # Private stage only. Copy toward the start in bounded chunks; each read
    # finishes before writing its overlapping earlier destination.
    cursor=12
    with Path(path).open('r+b') as stream:
        for start,end,discard,pad in rows:
            if discard:continue
            remaining=end-start
            if cursor!=start:
                src=start;dst=cursor
                while remaining:
                    stream.seek(src);chunk=stream.read(min(1024*1024,remaining))
                    if not chunk:raise OSError('Container chunk changed during cleanup')
                    stream.seek(dst);stream.write(chunk)
                    src+=len(chunk);dst+=len(chunk);remaining-=len(chunk)
            if pad:
                stream.seek(cursor+end-start-1);stream.write(b'\0')
            cursor+=end-start
        stream.seek(4);stream.write((cursor-8).to_bytes(4,order))
        stream.truncate(cursor)


def scrub_before_write(path,audio,family,report):
    require_supported(report)
    if isinstance(audio,(legacy.WAVE,legacy.AIFF)):
        scrub_chunks(path,isinstance(audio,legacy.WAVE))
    elif isinstance(audio,FLAC):
        _,_,blocked=flac_layout(path,clean=True)
        require_supported({'blocked':blocked})
    elif family=='mp4':
        privacy.mp4_inventory(path,audio,clean=True)
    elif isinstance(audio,legacy.MP3):
        ape=secondary_ape(path)
        if ape is not None:ape.delete()


def scrub_audio(audio,family):
    if isinstance(audio,FLAC):
        audio.metadata_blocks[:]=[block for block in audio.metadata_blocks if block.code in FLAC_KEEP]
    if family=='vorbis' and audio.tags is not None and hasattr(audio.tags,'vendor'):
        audio.tags.vendor=VENDOR


def save_audio(audio,family):
    if isinstance(audio,FLAC):audio.save(deleteid3=True)
    elif family=='id3':
        if isinstance(audio,legacy.MP3):audio.save(v2_version=4,v1=0)
        else:audio.save(v2_version=4)
    else:audio.save()
