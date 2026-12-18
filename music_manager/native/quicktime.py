"""Resolve chapter bytes from local sample tables before allowing stage edits."""
from hashlib import sha256
from heapq import merge
from struct import iter_unpack, unpack

from .container_privacy import LayoutError, atoms, chapter_labels, read_at


def require(condition, message='Inconsistent MP4 chapter sample tables'):
    if not condition:
        raise LayoutError(message)


def boxes(stream, span):
    result={}
    for index,(kind,start,end) in enumerate(atoms(stream,*span)):
        require(index<4096,'MP4 box directory exceeds supported inspection size')
        require(kind not in (b'uuid',b'moof',b'mvex',b'cmov',b'XMP_',b'ID32'),
                'Opaque, compressed or fragmented MP4 metadata requires manual review')
        if kind in (b'free',b'skip'):
            for pos in range(start,end,65536):
                require(not any(read_at(stream,pos,min(65536,end-pos))),
                        'Nonempty MP4 padding requires manual review')
        result.setdefault(kind,[]).append((start,end))
    return result


def one(directory,key):
    entries=directory.get(key,())
    require(len(entries)==1,'Missing or competing MP4 structural boxes')
    return entries[0]


def field(stream,span,offset,size):
    start,end=span
    require(offset+size<=end,'Truncated MP4 structural field')
    return read_at(stream,start+offset,size)


def number(stream,span,offset=0):
    return int.from_bytes(field(stream,span,offset,4),'big')


def table(stream,span,fmt,width):
    require(number(stream,span)==0)
    count=number(stream,span,4)
    require(count and span[1]-span[0]==8+count*width)
    return count,rows(stream,span[0]+8,count,fmt,width)


def rows(stream,start,count,fmt,width):
    for i in range(0,count,2048):
        yield from iter_unpack(fmt,read_at(stream,start+i*width,min(2048,count-i)*width))


def digest_box(stream,timing,kind,span):
    start,end=span
    timing.update(kind+(end-start).to_bytes(8,'big'))
    for pos in range(start,end,65536):
        timing.update(read_at(stream,pos,min(65536,end-pos)))


def samples(stream,track,is_text,timing):
    """Stream ordered sample ranges. File reads always use absolute offsets."""
    media=boxes(stream,one(track,b'mdia'))
    info=boxes(stream,one(media,b'minf'))
    refs=one(boxes(stream,one(info,b'dinf')),b'dref')
    require(field(stream,refs,0,8)==bytes(7)+b'\x01')
    url=one(boxes(stream,(refs[0]+8,refs[1])),b'url ')
    require(refs[1]-refs[0]==20 and field(stream,url,0,4)==bytes(3)+b'\x01',
            'External MP4 media references are unsupported')
    st=boxes(stream,one(info,b'stbl'))
    require(not set(st).intersection((b'stz2',b'saio',b'saiz',b'senc',b'ctts')),
            'Unsupported MP4 auxiliary data or timing layout')
    desc=one(st,b'stsd')
    require(field(stream,desc,0,8)==bytes(7)+b'\x01')
    entries=boxes(stream,(desc[0]+8,desc[1]))
    require(len(entries)==1)
    codec=next(iter(entries))
    require(codec in ((b'text',) if is_text else (b'mp4a',b'alac')),
            'Unsupported QuickTime chapter or audio sample description')
    require(field(stream,one(entries,codec),0,8)==bytes(7)+b'\x01')
    sizes=one(st,b'stsz')
    require(number(stream,sizes)==0)
    fixed,total=unpack('>II',field(stream,sizes,4,8))
    require(total and sizes[1]-sizes[0]==12+(0 if fixed else 4*total))
    lengths=rows(stream,sizes[0]+12,total,'>I',4)
    clock=one(st,b'stts')
    _,runs=table(stream,clock,'>II',8)
    timed=0
    for n,delta in runs:
        require(n and delta)
        timed+=n
    require(timed==total)
    mdhd=one(media,b'mdhd')
    version=field(stream,mdhd,0,1)[0]
    require(version in (0,1) and number(stream,mdhd,20 if version else 12)>0,
            'Invalid MP4 media time scale')
    for key,span in ((b'tkhd',one(track,b'tkhd')),(b'mdhd',one(media,b'mdhd')),(b'stts',clock)):
        digest_box(stream,timing,key,span)
    if b'edts' in track:
        digest_box(stream,timing,b'edts',one(track,b'edts'))
    require((b'stco' in st) != (b'co64' in st))
    chunks,locations=(table(stream,one(st,b'stco'),'>I',4) if b'stco' in st
                      else table(stream,one(st,b'co64'),'>Q',8))
    _,mapping=table(stream,one(st,b'stsc'),'>III',12)
    change=next(mapping)
    require(change[0]==1)
    used=previous=0
    for index,(pos,) in enumerate(locations,1):
        if change and change[0]==index:
            _,per_chunk,description=change
            require(per_chunk and description==1)
            change=next(mapping,None)
            require(change is None or index<change[0]<=chunks)
        require(pos>=previous and used+per_chunk<=total)
        used+=per_chunk
        if not is_text:
            size=fixed*per_chunk
            if not fixed:
                for _ in range(per_chunk):
                    length=next(lengths)[0]
                    require(length)
                    size+=length
            yield pos,pos+size,False
            pos+=size
        else:
            for _ in range(per_chunk):
                size=fixed or next(lengths)[0]
                yield pos,pos+size,True
                pos+=size
        previous=pos
    require(used==total)


def chapter_track(stream,tracks,mdat,timing):
    sound,text=tracks
    references=boxes(stream,one(sound,b'tref'))
    require(set(references)=={b'chap'},'Competing MP4 track references')
    target=one(references,b'chap')
    require(target[1]-target[0]==4 and b'tref' not in text,
            'Ambiguous QuickTime chapter references')
    ids=[]
    for track in tracks:
        header=one(track,b'tkhd')
        version=field(stream,header,0,1)[0]
        require(version in (0,1))
        ids.append(number(stream,header,20 if version else 12))
    require(all(ids) and ids[0]!=ids[1] and ids[1]==number(stream,target),
            'QuickTime chapter reference does not identify the text track')
    cursor,limit=mdat
    labels=[]
    for start,end,is_text in merge(samples(stream,sound,False,timing),samples(stream,text,True,timing)):
        require(start==cursor and end<=limit,'MP4 audio and chapter ranges overlap or leave unclassified media')
        cursor=end
        if not is_text:
            continue
        length=int.from_bytes(field(stream,(start,end),0,2),'big')
        tail=end-start-2-length
        require(tail==0 or (tail==12 and read_at(stream,end-12,12)==
                b'\x00\x00\x00\x0cencd\x00\x00\x01\x00'),'Unsupported QuickTime chapter decoration')
        data=read_at(stream,start+2,length)
        try:
            data.decode('utf-8')
        except UnicodeDecodeError:
            raise LayoutError('Unsupported QuickTime chapter character encoding') from None
        timing.update(length.to_bytes(2,'big')+bytes([tail]))
        if data!=b' '*length:
            require(len(labels)<65536,'QuickTime chapter edit list exceeds supported inspection size')
            labels.append((start+2,length))
    require(cursor==limit,'Unclassified MP4 media after chapter samples')
    return labels


def inspect_movie(stream,audio):
    root=boxes(stream,(0,stream.seek(0,2)))
    movie=boxes(stream,one(root,b'moov'))
    require(not ({b'meta',b'udta',b'chpl'} & root.keys()) and not ({b'meta',b'chpl'} & movie.keys()),
            'Unexpected MP4 metadata outside the supported user data directory')
    timing=sha256()
    labels=[]
    user=boxes(stream,one(movie,b'udta')) if b'udta' in movie else {}
    require(set(user)<={b'meta',b'chpl',b'free'},'Unclassified MP4 movie user data requires manual review')
    if b'meta' in user:
        meta=one(user,b'meta')
        require(number(stream,meta)==0,'Unsupported MP4 metadata header')
        contents=boxes(stream,(meta[0]+4,meta[1]))
        require(set(contents)<={b'hdlr',b'ilst',b'free'} and all(len(v)==1 for k,v in contents.items() if k!=b'free'),
                'Opaque or competing MP4 metadata directories require manual review')
    if b'chpl' in user:
        timing.update(b'chpl')
        labels=chapter_labels(stream,*one(user,b'chpl'),timing)
    else:
        require(not getattr(audio,'chapters',None),'Unresolved MP4 chapter list')
    tracks=movie.get(b'trak',[])
    require(len(tracks) in (1,2),'Unsupported MP4 track count')
    by_kind={}
    for span in tracks:
        track=boxes(stream,span)
        require(not ({b'udta',b'meta',b'chpl'} & track.keys()),'Track-level MP4 metadata requires manual review')
        media=boxes(stream,one(track,b'mdia'))
        kind=field(stream,one(media,b'hdlr'),8,4)
        require(kind in (b'soun',b'text') and kind not in by_kind,'Unrecognized or competing MP4 tracks')
        by_kind[kind]=track
    require(b'soun' in by_kind,'Missing MP4 audio track')
    if b'text' in by_kind:
        timing.update(b'chap')
        header=one(movie,b'mvhd')
        version=field(stream,header,0,1)[0]
        require(version in (0,1) and number(stream,header,20 if version else 12)>0,
                'Invalid MP4 movie time scale')
        digest_box(stream,timing,b'mvhd',header)
        labels.extend(chapter_track(stream,(by_kind[b'soun'],by_kind[b'text']),one(root,b'mdat'),timing))
    else:
        require(b'tref' not in by_kind[b'soun'],'Unresolved MP4 track reference')
    return labels,timing.hexdigest()
