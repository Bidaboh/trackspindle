"""Safe, deterministic embedded image selection. Never modifies a source file."""
import hashlib
import io
import re
import struct
import warnings
from PIL import Image, ImageOps, features
from . import metadata_policy, portable_tags, metadata_fields

INPUT_FORMATS=['JPEG','PNG','BMP','GIF']+(['WEBP'] if features.check('webp') else [])
AVIF=features.check_module('avif')
NETPBM=re.compile(rb'P[56][ \t\n]{1,32}([1-9][0-9]{0,4})[ \t\n]{1,32}([1-9][0-9]{0,4})[ \t\n]{1,32}255[ \t\n]')
MAX_BYTES = 25 * 1024 * 1024
MAX_PIXELS = 32_000_000
TYPES = {3:'front', 4:'back', 5:'booklet', 6:'medium',
         7:'artist', 8:'artist', 9:'artist', 10:'artist', 11:'artist', 12:'artist', 13:'artist'}


class ArtworkPolicyError(ValueError):
    # Fixed public messages only. Never include source metadata.
    pass


def kind(pic):
    return TYPES.get(pic['type'], 'other')


def jpeg_without_metadata(data):
    """Keep JPEG coding tables/scans, not APP or comment payloads.
    Validate marker boundaries including progressive scans and reject trailers.
    """
    if not data.startswith(b'\xff\xd8'):
        raise ValueError('Invalid JPEG')
    out=bytearray(data[:2]); pos=2; scan=False
    while pos<len(data):
        if scan:
            end=data.find(b'\xff',pos)
            if end<0:raise ValueError('Missing JPEG end')
            out.extend(data[pos:end]);pos=end
        start=pos
        if data[pos]!=255:raise ValueError('Invalid JPEG marker')
        while pos<len(data) and data[pos]==255:pos+=1
        if pos==len(data):raise ValueError('Truncated JPEG marker')
        marker=data[pos];pos+=1
        if scan and (marker==0 or 208<=marker<=215):
            out.extend(data[start:pos]);continue
        scan=False
        if marker==217:
            if pos!=len(data):raise ValueError('JPEG contains trailing data')
            out.extend(b'\xff\xd9');return bytes(out)
        if marker in (0,216,1) or 208<=marker<=215 or pos+2>len(data):
            raise ValueError('Unexpected JPEG marker')
        size=int.from_bytes(data[pos:pos+2],'big')
        if size<2 or pos+size>len(data):raise ValueError('Invalid JPEG segment')
        # Keep only a strictly structured, thumbnail-free JFIF header
        # (no arbitrary APP payload). It carries nonprivate pixel density.
        segment=data[pos+2:pos+size]
        jfif=(marker==224 and len(segment)==14 and segment.startswith(b'JFIF\0') and segment[-2:]==b'\0\0')
        if (marker not in range(224,240) and marker!=254) or jfif:
            out.extend(data[start:pos+size])
        pos+=size
        if marker==218:scan=True
    raise ValueError('Missing JPEG end')


def png_without_metadata(data):
    if not data.startswith(b'\x89PNG\r\n\x1a\n'):raise ValueError('Invalid PNG')
    # Retain only raster, transparency and standard non-private rendering
    # parameters. Pillow verifies CRC and image validity before this step.
    keep={b'IHDR',b'PLTE',b'IDAT',b'IEND',b'tRNS',b'gAMA',b'cHRM',b'sRGB',b'pHYs',b'sBIT'}
    pos=8;out=bytearray(data[:8])
    while pos+12<=len(data):
        size,typ=struct.unpack('>I4s',data[pos:pos+8])
        end=pos+size+12
        if end>len(data):raise ValueError('Truncated PNG')
        if typ in keep:out.extend(data[pos:end])
        elif not typ[0]&32:raise ValueError('Unknown critical PNG chunk')
        pos=end
        if typ==b'IEND':
            if pos!=len(data):raise ValueError('PNG contains trailing data')
            return bytes(out)
    raise ValueError('Missing PNG end')


def input_formats(data,occupied):
    # Restrict extra decoders to their own signatures. Do not let the
    # generic Netpbm reader accept arbitrary precision or float rasters.
    if data.startswith((b'II*\x00',b'MM\x00*')):
        order='little' if data[:2]==b'II' else 'big'
        directory=int.from_bytes(data[4:8],order)
        count=int.from_bytes(data[directory:directory+2],order)
        end=directory+2+count*12
        if directory<8 or not count or end+4>len(data):
            raise ArtworkPolicyError('Incomplete TIFF image directory.')
        if any(data[end:end+4]):
            raise ArtworkPolicyError('Multi-page TIFF artwork requires a single selected image.')
        seen=set()
        occupied.extend([(0,8),(directory,end+4)])
        widths={1:1,2:1,3:2,4:4,5:8,6:1,7:1,8:2,9:4,10:8,11:4,12:8}
        for pos in range(directory+2,end,12):
            tag=int.from_bytes(data[pos:pos+2],order)
            if tag in seen or tag in (330,34665,34853,40965,513,514):
                raise ArtworkPolicyError('TIFF contains competing or nested image directories.')
            seen.add(tag)
            unit=widths.get(int.from_bytes(data[pos+2:pos+4],order))
            items=int.from_bytes(data[pos+4:pos+8],order)
            if (not unit or not items or (tag in (273,279) and items>8192)
                    or (tag in (256,257,259,262,274,277,278,284) and items!=1)
                    or (tag in (258,338,339) and items>4)):
                raise ArtworkPolicyError('Unsupported TIFF field or strip count.')
            length=unit*items
            if length>4:
                start=int.from_bytes(data[pos+8:pos+12],order)
                occupied.append((start,start+length))
        check_ranges(occupied,len(data))
        return ['TIFF']
    if data.startswith((b'P5',b'P6')):
        match=NETPBM.match(data)
        if not match:
            raise ArtworkPolicyError('Use binary PGM or PPM with an 8-bit, comment-free header.')
        width,height=map(int,match.groups())
        if len(data)-match.end()!=width*height*(1 if data[:2]==b'P5' else 3):
            raise ArtworkPolicyError('Incomplete or concatenated Netpbm picture.')
        return ['PPM']
    if data[4:8]==b'ftyp' and data[8:12] in (b'avif',b'avis'):
        if not AVIF:
            raise ArtworkPolicyError('AVIF decoding is unavailable in this installation.')
        if data[8:12]==b'avis':
            raise ArtworkPolicyError('AVIF sequences cannot be preserved as one image.')
        return ['AVIF']
    return INPUT_FORMATS


def check_ranges(spans,size):
    last=0
    for start,end in sorted(spans):
        if start<last or end<=start or end>size:
            raise ArtworkPolicyError('Overlapping or incomplete TIFF image data.')
        last=end


def check_raster(im,data,occupied):
    if im.format=='TIFF':
        tags=im.tag_v2
        channels=len(im.getbands())
        if (im.mode not in ('RGB','RGBA','L') or tags.get(259,1)!=1
                or tags.get(284,1)!=1 or tags.get(262) not in (1,2)
                or tags.get(258)!=(8,)*channels or tags.get(277,1)!=channels
                or tags.get(339,(1,)*channels)!=(1,)*channels
                or tags.get(274,1) not in range(1,9)
                or (channels==4 and tags.get(338)!=(2,))
                or any(key in tags for key in (322,323,324,325))):
            raise ArtworkPolicyError('Use a single uncompressed 8-bit grayscale, RGB or straight-alpha RGBA TIFF.')
        offsets=tags.get(273,())
        lengths=tags.get(279,())
        rows=tags.get(278,im.height)
        if rows<=0 or len(offsets)!=len(lengths) or len(offsets)!=(im.height+rows-1)//rows:
            raise ArtworkPolicyError('Incomplete TIFF strip directory.')
        strips=[]
        for i,(start,length) in enumerate(zip(offsets,lengths)):
            if length!=im.width*channels*min(rows,im.height-i*rows):
                raise ArtworkPolicyError('Unexpected TIFF strip size.')
            strips.append((start,start+length))
        check_ranges(occupied+strips,len(data))
    if im.format in ('TIFF','AVIF') and im.info.get('icc_profile'):
        raise ArtworkPolicyError('Convert this color-profiled picture to standard RGB before embedding.')
    if im.format=='AVIF' and getattr(im,'n_frames',1)!=1:
        raise ArtworkPolicyError('AVIF sequences cannot be preserved as one image.')


def clean(pic,*,inspection=None):
    try:
        return clean_image(pic,inspection)
    except ArtworkPolicyError:
        raise
    except (Image.DecompressionBombError,Image.DecompressionBombWarning):
        raise ArtworkPolicyError('Image exceeds safe decoding dimensions.') from None
    except (OSError,ValueError,TypeError,KeyError,IndexError,OverflowError,EOFError,
            SyntaxError,AttributeError,struct.error,RuntimeError,ZeroDivisionError):
        raise ArtworkPolicyError('Unsupported image format, damaged data or unsafe image metadata.') from None


def clean_image(pic,inspection):
    data=pic['data']
    if not 0<len(data)<=MAX_BYTES:
        raise ArtworkPolicyError('Empty artwork or image larger than 25 MiB.')
    occupied=[]
    formats=input_formats(data,occupied)
    with warnings.catch_warnings():
        warnings.simplefilter('error',Image.DecompressionBombWarning)
        with Image.open(io.BytesIO(data),formats=formats) as im:
            w,h=im.size
            if inspection is not None:
                label=('PGM' if data[:2]==b'P5' else 'PPM') if im.format=='PPM' else im.format
                inspection.update(width=w,height=h,mime=label)
            # Do not walk an entire animated GIF to count frames.
            if min(w,h)<1 or max(w,h)>8192 or w*h>MAX_PIXELS:
                raise ArtworkPolicyError('Image exceeds 8192 pixels per side or 32 million pixels overall.')
            check_raster(im,data,occupied)
            if getattr(im,'is_animated',False):
                raise ArtworkPolicyError('Animated artwork cannot be preserved as a static image.')
            fmt=im.format
            im.verify()
        with Image.open(io.BytesIO(data),formats=formats) as im:
            im.load()
            if im.format in ('TIFF','AVIF','PPM') and im.mode not in ('RGB','L','RGBA'):
                raise ArtworkPolicyError('Unsupported artwork color or precision.')
            orientation=im.getexif().get(274,1)
            if fmt=='JPEG' and orientation==1 and im.mode in ('RGB','L') and not im.info.get('icc_profile') and not im.info.get('adobe'):
                # Strip metadata without changing compressed image samples.
                data=jpeg_without_metadata(data)
                mode=im.mode
            elif fmt=='PNG' and orientation==1 and not im.info.get('icc_profile'):
                data=png_without_metadata(data)
                mode='RGBA' if 'A' in im.getbands() or 'transparency' in im.info else 'RGB'
            else:
                image=ImageOps.exif_transpose(im)
                mode='RGBA' if 'A' in image.getbands() or 'transparency' in image.info else 'RGB'
                # New pixel-only image, no inherited EXIF, ICC, comments, text,
                # thumbnails, application segments or private descriptors.
                image=image.convert(mode)
                pixels=Image.new(mode,image.size);pixels.paste(image)
                w,h=pixels.size
                out=io.BytesIO()
                if fmt=='JPEG':
                    pixels.convert('RGB').save(out,format='JPEG',quality=95,subsampling=0)
                    data=jpeg_without_metadata(out.getvalue());mode='RGB'
                else:
                    pixels.save(out,format='PNG',compress_level=6);data=out.getvalue()
            if len(data)>MAX_BYTES:raise ArtworkPolicyError('Cleaned image exceeds 25 MiB.')
    desc=pic.get('desc') or ''
    if desc:
        try:desc=metadata_fields.safe_text(desc)
        except (TypeError,ValueError):desc=''
    typ=int(pic['type'])
    if not 0<=typ<=20:raise ArtworkPolicyError('Unrecognized picture type.')
    return {'data':data,'mime':'image/jpeg' if fmt=='JPEG' else 'image/png',
            'type':typ,'desc':desc,'width':w,'height':h,
            'depth':{'L':8,'RGB':24,'RGBA':32}[mode],'colors':0}


def picture(data,typ=3):
    return clean({'data':data,'type':typ,'desc':''})


def quality(pic):
    return min(pic['width'],pic['height']),pic['width']*pic['height']


def select(candidates,rule):
    target=metadata_policy.artwork_target(rule)
    if not candidates or target is None:return None
    mode,value=target
    def score(p):
        w,h=p['width'],p['height']
        distance=abs(len(p['data'])-value) if mode=='bytes' else abs(w-value)+abs(h-value) if mode=='dimensions' else 0
        a,b=quality(p)
        return distance,-a,-b,p['mime']!='image/png',hashlib.sha256(p['data']).hexdigest()
    return min(candidates,key=score)


def better(candidate,original):
    # Avoid replacing transparent/lossless PNGs with lossy JPEGs or
    # swapping artwork of a materially different aspect ratio.
    w,h=candidate['width'],candidate['height']
    x,y=original['width'],original['height']
    return (candidate['type']==original['type'] and w>=x and h>=y and w*h>x*y
            and abs(w*y-h*x)<=0.03*h*x
            and not (original['mime']=='image/png' and candidate['mime']!='image/png')
            and not (original['depth']==32 and candidate['depth']!=32))


def format_reason(family):
    return {'mp4':'MP4 cover tags can preserve front covers only.',
            'ape':'APEv2 supports one front and one back cover.',
            'vorbis':'The picture exceeds the 24-bit FLAC picture block size.'}.get(
                family,'This artwork cannot be represented in the target format.')


def failure_reason(error):
    if isinstance(error,ArtworkPolicyError):return str(error)
    if isinstance(error,(Image.DecompressionBombError,Image.DecompressionBombWarning)):
        return 'Image exceeds safe decoding dimensions.'
    return 'Unsupported image format, damaged data or unsafe image metadata.'


def representable(family,pics):
    # MP4 has an untyped cover list; only front can round-trip. APEv2
    # has a single slot per front/back. FLAC metadata blocks are 24-bit.
    # Never silently mislabel another artwork type as front.
    result=[]; omitted=[]
    for pic in pics:
        typ=kind(pic)
        if (family=='mp4' and typ!='front' or family=='ape' and
                (pic['type'] not in (3,4) or any(p['type']==pic['type'] for p in result)) or
                family=='vorbis' and 32+len(pic['mime'])+len(pic['desc'].encode('utf-8'))+len(pic['data'])>=(1<<24)):
            omitted.append(typ);continue
        p=dict(pic)
        if family=='mp4':p.update(type=3,desc='')
        if family=='ape':p.update(desc='')
        if family=='id3':
            # APIC frame identity is description, not type. Keep distinct
            # safe pictures even if their original descriptions were blank.
            base=p['desc'];n=1
            while any(q['desc']==p['desc'] for q in result):
                n+=1;p['desc']=f'{base} ({n})'.strip()
        result.append(p)
    return result,omitted


def plan(path,policy,family,candidates=(),inventory=None,*,raw=None):
    inventory=inventory or portable_tags.read(path)
    if raw is None:
        raw=portable_tags.pictures(path,inventory)
    originals=[];unsafe=0
    for q in raw:
        try:originals.append(clean(q))
        except (OSError,ValueError,TypeError,KeyError,Image.DecompressionBombError,Image.DecompressionBombWarning,EOFError,SyntaxError,struct.error) as exc:
            if policy['artwork'][kind(q)]['mode']!='force_remove':
                raise ArtworkPolicyError(f'Cannot preserve {kind(q)} artwork. {failure_reason(exc)} Source left unchanged.') from None
            unsafe+=1
    selected=[];summary={}
    for typ,rule in policy['artwork'].items():
        old=[p for p in originals if kind(p)==typ]
        # Additional types have no automatic network source; candidates
        # include original variants so Force Embed can select one.
        offered=old+[p for p in candidates if kind(p)==typ]
        available=[p for p in offered if not representable(family,[p])[1]]
        incompatible=bool(offered and not available)
        mode=rule['mode']
        if mode=='upgrade' and len(old)==1 and metadata_policy.artwork_target(rule)[0]=='best':
            available=[p for p in available if better(p,old[0])]
        choice=select(available,rule)
        keep=old;status='retained' if old else 'missing'
        if mode=='force_remove':keep=[];status='removed' if old else 'absent'
        elif mode=='ignore':status='preserved' if old else 'absent'
        elif mode=='force_embed':
            if choice:keep=[choice];status='selected'
            else:status='candidate unavailable'
        elif mode in ('missing','upgrade'):
            if not old and choice:keep=[choice];status='added'
            elif not old:status='candidate unavailable'
            elif mode=='upgrade':
                # Dimensions alone cannot tell which of several distinct
                # originals a replacement depicts. Preserve the whole set.
                if len(old)>1:status='multiple originals preserved'
                elif choice and better(choice,old[0]):
                    keep=[{**choice,'desc':old[0]['desc'] or choice['desc']}]
                    status='upgraded'
                else:status='original retained without a clear upgrade'
        if incompatible and status=='candidate unavailable':status=format_reason(family)
        selected.extend(keep)
        summary[typ]={'status':status,'images':[describe(p) for p in keep]}
    selected,omitted=representable(family,selected)
    if omitted and inventory.family==family:
        raise ArtworkPolicyError(format_reason(family)+' Existing artwork was left unchanged.')
    for typ in set(omitted):
        summary[typ]['status']=f'{omitted.count(typ)} omitted. '+format_reason(family)
    for typ in summary:summary[typ]['images']=[describe(p) for p in selected if kind(p)==typ]
    return selected,{'types':summary,'legacy_images':sum(bool(q.get('legacy')) for q in raw),'unsafe_images_removed':unsafe,'unsupported_types':sorted(set(omitted)),'omitted_images':len(omitted),
                     'omission_reason':format_reason(family) if omitted else ''}


def describe(pic):
    return {'type':kind(pic),'width':pic['width'],'height':pic['height'],
            'bytes':len(pic['data']),'mime':pic['mime']}


def matches(path,pics):
    return portable_tags.pictures_match(path,pics)



def inspect_pictures(path):
    result=[]
    for q in portable_tags.pictures(path):
        row={'type':kind(q),'bytes':len(q['data']),'mime':'unknown','status':'unavailable or unsafe'}
        try:
            sanitized=clean(q,inspection=row)
            row['cleaned']=describe(sanitized)
            if q.get('legacy'):row['status']='legacy picture needs conversion'
            elif row['mime'] in ('TIFF','PGM','PPM','AVIF'):
                row['status']='Static image converted to PNG for embedding'
            elif sanitized['data']!=q['data'] or sanitized['desc']!=q['desc']:row['status']='conversion or privacy cleanup needed'
            else:row['status']='valid'
        except (OSError,ValueError,TypeError,KeyError,Image.DecompressionBombError,Image.DecompressionBombWarning,EOFError,SyntaxError,struct.error) as exc:
            row['status']=failure_reason(exc)
        result.append(row)
    return result
