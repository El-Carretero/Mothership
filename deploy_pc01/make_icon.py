"""Encode the requested album artwork as small, 8-bit Windows icon frames."""
from pathlib import Path
from PIL import Image
import io
import struct

root=Path(__file__).resolve().parent/'assets'
cover=Image.open(root/'mothership-cover.jpg').convert('RGB')
sizes=(16,24,32,48,64)
frames=[]
for size in sizes:
    artwork=cover.copy()
    artwork.thumbnail((size,size),Image.Resampling.LANCZOS)
    canvas=Image.new('RGB',(size,size),'black')
    canvas.paste(artwork,((size-artwork.width)//2,(size-artwork.height)//2))
    indexed=canvas.quantize(colors=256,method=Image.Quantize.MEDIANCUT,dither=Image.Dither.NONE)
    stream=io.BytesIO()
    indexed.save(stream,format='DIB')
    dib=bytearray(stream.getvalue())
    assert struct.unpack_from('<H',dib,14)[0]==8
    struct.pack_into('<i',dib,8,size*2)
    dib.extend(bytes(((size+31)//32)*4*size))  # DWORD-aligned opaque AND mask.
    frames.append(bytes(dib))
offset=6+16*len(sizes)
directory=bytearray(struct.pack('<HHH',0,1,len(sizes)))
for size,frame in zip(sizes,frames):
    directory.extend(struct.pack('<BBBBHHII',size,size,0,0,1,8,len(frame),offset))
    offset+=len(frame)
path=root/'mothership-8bit.ico'
path.write_bytes(bytes(directory)+b''.join(frames))
icon=Image.open(path)
assert icon.ico.sizes()=={(size,size) for size in sizes}
print(f'8-bit ICO verified: {sizes}, {path.stat().st_size} bytes')
