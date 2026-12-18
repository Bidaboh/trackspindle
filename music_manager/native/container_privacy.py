"""Bounded inspection of secondary metadata. Writes are for private stages only."""
from pathlib import Path
from struct import unpack


class LayoutError(ValueError):
    """Fixed diagnostics only. Never include file bytes or inherited strings."""


def read_at(stream, offset, length):
    stream.seek(offset)
    data=stream.read(length)
    if len(data)!=length:
        raise LayoutError('Truncated container metadata')
    return data


def flac_trailer(stream, audio_start, size):
    """Return start of one complete terminal APEv2 tag, optionally before ID3v1."""
    end=size
    if end>=128 and read_at(stream,end-128,3)==b'TAG':
        if read_at(stream,end-32,8)==b'APETAGEX':
            raise LayoutError('Ambiguous FLAC APEv2 and ID3v1 boundaries')
        end-=128
    if end>=9 and read_at(stream,end-9,9) in (b'LYRICS200',b'LYRICSEND'):
        raise LayoutError('Unsupported FLAC lyrics trailer')
    if end<32:
        return None
    footer=read_at(stream,end-32,32)
    if footer[:8]!=b'APETAGEX':
        return None
    version,length,count,flags=unpack('<4I',footer[8:24])
    invalid='Unrecognized or inconsistent FLAC APEv2 trailer'
    if (version!=2000 or flags not in (0,0x80000000) or any(footer[24:])
            or length<32 or count>(length-32)//11):
        raise LayoutError(invalid)
    pos=end-length
    start=pos-(32 if flags else 0)
    if start<=audio_start:
        raise LayoutError(invalid)
    if flags:
        expected=footer[:20]+(flags|0x20000000).to_bytes(4,'little')+footer[24:]
        if read_at(stream,start,32)!=expected:
            raise LayoutError(invalid)
    if start>=128 and read_at(stream,start-128,3)==b'TAG':
        raise LayoutError('Unexpected ID3v1 before FLAC APEv2')
    if start>=32 and read_at(stream,start-32,8)==b'APETAGEX':
        raise LayoutError('Competing FLAC APEv2 tags')
    # Walk item boundaries without loading binary values or exposing keys.
    keys=set()
    limit=end-32
    for _ in range(count):
        if pos+11>limit:
            raise LayoutError(invalid)
        size,item_flags=unpack('<II',read_at(stream,pos,8))
        pos+=8
        key,separator,_=read_at(stream,pos,min(256,limit-pos)).partition(b'\0')
        if (not separator or len(key)<2 or any(c<32 or c>126 for c in key)
                or key.lower() in keys or item_flags>5):
            raise LayoutError(invalid)
        keys.add(key.lower())
        pos+=len(key)+1+size
        if pos>limit:
            raise LayoutError(invalid)
    if pos!=limit:
        raise LayoutError(invalid)
    return start


def atoms(stream, pos, end):
    while pos<end:
        if end-pos<8:
            raise LayoutError('Truncated MP4 atom header')
        size,kind=unpack('>I4s',read_at(stream,pos,8))
        header=8
        if size==1:
            if end-pos<16:
                raise LayoutError('Truncated extended MP4 header')
            size=int.from_bytes(read_at(stream,pos+8,8),'big')
            header=16
        elif size==0:
            size=end-pos
        if size<header or size>end-pos:
            raise LayoutError('Invalid MP4 atom boundaries')
        yield kind,pos+header,pos+size
        pos+=size


def chapter_labels(stream,pos,end,timing):
    # Nero chpl v1, zero flags/reserved word, then a byte count and
    # timestamp/byte-length/title tuples. Only blank the actual title bytes.
    invalid='Unsupported MP4 chapter list layout'
    if end-pos<9 or read_at(stream,pos,8)!=b'\x01'+bytes(7):
        raise LayoutError(invalid)
    count=read_at(stream,pos+8,1)[0]
    pos+=9
    last=-1
    labels=[]
    for _ in range(count):
        if pos+9>end:
            raise LayoutError(invalid)
        timestamp,length=unpack('>QB',read_at(stream,pos,9))
        pos+=9
        if timestamp<=last or pos+length>end:
            raise LayoutError(invalid)
        last=timestamp
        timing.update(timestamp.to_bytes(8,"big")+bytes([length]))
        if read_at(stream,pos,length)!=b' '*length:
            labels.append((pos,length))
        pos+=length
    if pos!=end:
        raise LayoutError(invalid)
    return labels


def mp4_inventory(path,audio,*,clean=False):
    from .quicktime import inspect_movie
    with Path(path).open('r+b' if clean else 'rb') as stream:
        labels,timing=inspect_movie(stream,audio)
        if clean:
            for offset,length in labels:
                stream.seek(offset)
                if stream.write(b' '*length)!=length:
                    raise LayoutError('Incomplete chapter label cleanup')
        return len(labels),timing
