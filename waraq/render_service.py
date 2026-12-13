"""A persistent, isolated PDF renderer with encrypted temporary IPC."""
from dataclasses import asdict
from pathlib import Path
import hashlib,json,os,tempfile,time,uuid
from collections import OrderedDict
from PySide6.QtCore import QObject,QProcess,QTimer,Signal
from .core import atomic_write
from .projects import protect_local,unprotect_local
from .tasks import TaskThread,worker_command


class ImageCache:
    """Bound decoded pixel cost as well as compressed bytes, with LRU eviction."""
    def __init__(self, budget=48 * 1024 * 1024):
        self.budget=budget;self.used=0;self.items=OrderedDict()

    def get(self,key):
        entry=self.items.get(key)
        if entry is None:return None
        self.items.move_to_end(key)
        return entry[0]

    def put(self,key,png,pixels):
        cost=max(len(png),pixels*4)
        previous=self.items.pop(key,None)
        if previous:self.used-=previous[1]
        if cost>self.budget:return
        while self.items and self.used+cost>self.budget:
            _,(_,removed)=self.items.popitem(last=False);self.used-=removed
        self.items[key]=(png,cost);self.used+=cost


def pack(meta,data=b''):
    encoded=json.dumps(meta,ensure_ascii=False).encode('utf-8')
    return protect_local(len(encoded).to_bytes(4,'little')+encoded+data)


def unpack(data):
    data=unprotect_local(data);size=int.from_bytes(data[:4],'little')
    if size>len(data)-4:raise ValueError('رسالة عرض غير صالحة.')
    return json.loads(data[4:4+size]),data[4+size:]


class ProcessRenderer(QObject):
    def __init__(self,parent=None):
        super().__init__(parent);self.temp=None;self.process=None;self.pending={};self.ready=set();self.writing={};self.threads=set()
        self.timer=QTimer(self);self.timer.setInterval(30);self.timer.timeout.connect(self.poll)

    def start(self):
        if self.process and self.process.state() != QProcess.ProcessState.NotRunning:
            return
        if self.process:
            self.poll()
            self.process.deleteLater()
        if self.temp is None:
            self.temp = tempfile.TemporaryDirectory(prefix='waraq-render-')
            self.folder = Path(self.temp.name)
        self.process=QProcess(self);command=worker_command('--render-server',self.folder)
        self.process.start(command[0],command[1:]);self.timer.start()

    def submit(self,source,reference,scale,callback,*,reading=False,index=0,total=1,crop=None):
        self.start();kind='view' if reading else ('tile' if crop else 'thumb')
        if reading:
            for token,entry in list(self.pending.items()):
                if entry['kind']=='view':
                    queued=self.folder/('request-'+token+'.bin')
                    if not queued.exists() and entry['request']['source'] in self.ready:
                        (self.folder/('cancel-'+token)).touch()
                    self.pending.pop(token);queued.unlink(missing_ok=True)
        token=uuid.uuid4().hex;name=hashlib.sha256(reference.source.encode()).hexdigest()+'.source'
        request={'source':name,'reference':asdict(reference),'scale':scale,'reading':reading,'index':index,'total':total,'token':token,'kind':kind,'created':time.time_ns(),'crop':crop}
        self.pending[token]={'kind':kind,'callback':callback,'request':request}
        def dispatch():
            if token in self.pending:atomic_write(self.folder/('request-'+token+'.bin'),pack(request))
        if name in self.ready:dispatch()
        elif name in self.writing:self.writing[name].append(dispatch)
        else:
            self.writing[name]=[dispatch];folder=self.folder;data=source.data;password=source.password
            def write(report,cancelled):
                atomic_write(folder/name,pack({'password':password,'name':source.name},data))
            thread=TaskThread(write,self);self.threads.add(thread)
            def done():
                if self.temp and self.folder==folder and not thread.error:
                    self.ready.add(name)
                    for action in self.writing.pop(name,[]):action()
                self.threads.discard(thread);thread.deleteLater()
            def failed(message):
                self.writing.pop(name,None)
                for key,entry in list(self.pending.items()):
                    if entry['request']['source']==name:self.pending.pop(key);entry['callback']({'error':message},b'')
            thread.failed.connect(failed);thread.finished.connect(done);thread.start()
        return token

    def cancel_view(self):
        """Discard obsolete view requests when navigation starts, before the next render."""
        if not self.temp:return
        for token,entry in list(self.pending.items()):
            if entry['kind']!='view':continue
            queued=self.folder/('request-'+token+'.bin')
            if not queued.exists() and entry['request']['source'] in self.ready:
                (self.folder/('cancel-'+token)).touch()
            self.pending.pop(token,None);queued.unlink(missing_ok=True)

    def cancel_tiles(self):
        if not self.temp:return
        for token,entry in list(self.pending.items()):
            if entry['kind']!='tile':continue
            queued=self.folder/('request-'+token+'.bin')
            if not queued.exists() and entry['request']['source'] in self.ready:
                (self.folder/('cancel-'+token)).touch()
            self.pending.pop(token,None);queued.unlink(missing_ok=True)

    def poll(self):
        if not self.temp:return
        for path in self.folder.glob('result-*.bin'):
            token=path.stem.removeprefix('result-').removesuffix('-preview').removesuffix('-draft');entry=self.pending.get(token)
            try:
                meta,data=unpack(path.read_bytes())
                if not meta.get('intermediate'):self.pending.pop(token,None)
                if entry:entry['callback'](meta,data)
            except Exception as exc:
                self.pending.pop(token,None)
                if entry:entry['callback']({'error':str(exc)},b'')
            finally:path.unlink(missing_ok=True)
        if self.process.state()==QProcess.ProcessState.NotRunning and self.pending:
            pending=list(self.pending.values());self.pending.clear()
            for entry in pending:
                token = entry['request']['token']
                (self.folder / f'request-{token}.bin').unlink(missing_ok=True)
                entry['callback']({'error':'توقفت خدمة عرض PDF. انتقل إلى الصفحة مرة أخرى لإعادة المحاولة.'},b'')

    def close(self):
        self.timer.stop();self.pending.clear()
        for thread in list(self.threads):thread.wait()
        if self.process:
            (self.folder/'stop').touch();self.process.waitForFinished(1500)
            if self.process.state()!=QProcess.ProcessState.NotRunning:self.process.kill();self.process.waitForFinished(1500)
            self.process.deleteLater();self.process=None
        if self.temp:self.temp.cleanup();self.temp=None
        self.ready.clear();self.writing.clear();self.threads.clear()


def render_server(directory):
    os.environ['QT_QPA_PLATFORM']='offscreen'
    from PySide6.QtWidgets import QApplication
    from PySide6.QtCore import QByteArray,QBuffer,QIODevice
    from .rendering import ensure_font_support,render_page_image,text_overlay
    from .core import Document,PageRef,Overlay,Source
    from .textlayout import character_map,display_rect
    from .review import list_review
    from pypdf import PdfReader
    from io import BytesIO
    import pypdfium2 as pdfium
    app=QApplication.instance() or QApplication([]);ensure_font_support()
    folder=Path(directory);cache={};reading_cache={};images=ImageCache();pages=OrderedDict()
    try:
        while not (folder/'stop').exists():
            jobs=[]
            for path in folder.glob('request-*.bin'):
                try:request,_=unpack(path.read_bytes());jobs.append((request,path))
                except (OSError,ValueError):continue
            if not jobs:time.sleep(.025);continue
            # A newly selected page must not wait behind an obsolete zoom tile.
            priority={'view':0,'tile':1,'thumb':2}
            request,path=min(jobs,key=lambda item:(priority.get(item[0]['kind'],3),
                -item[0]['created'] if item[0]['kind'] in ('tile','view') else item[0]['created']))
            path.unlink(missing_ok=True);token=request['token'];png=b''
            cancelled=folder/('cancel-'+token)
            if cancelled.exists():
                cancelled.unlink(missing_ok=True);continue
            try:
                source_name=request['source']
                if not source_name.endswith('.source') or len(source_name)!=71 or '/' in source_name or '\\' in source_name:raise ValueError('مصدر عرض غير صالح.')
                if source_name not in cache:
                    meta,data=unpack((folder/source_name).read_bytes());pdf=pdfium.PdfDocument(data,password=meta['password'] or None)
                    cache[source_name]=(meta,data,pdf)
                    if len(cache)>3:
                        key=next(k for k in cache if k!=source_name)
                        for page_key in list(pages):
                            if page_key[0]==key:pages.pop(page_key).close()
                        cache.pop(key)[2].close()
                meta,data,pdf=cache[source_name];ref=request['reference'];extra=ref['rotation']
                temporary=None;page_index=ref['index']
                if ref['overlays']:
                    model=Document();reader=PdfReader(BytesIO(data))
                    if reader.is_encrypted:reader.decrypt(meta['password'])
                    model.sources['page']=Source(meta['name'],data,reader,meta['password'])
                    model.pages=[PageRef('page',page_index,extra,tuple(Overlay(**o) for o in ref['overlays']))]
                    view_data=model.build_bytes(overlay_renderer=text_overlay,preview_context=(request['index']+1,request['total']))
                    temporary=pdfium.PdfDocument(view_data);active=temporary;active_index=0;extra=0
                else:active=pdf;active_index=page_index;view_data=data
                page=None
                try:
                    page_key=(source_name,active_index)
                    if temporary is None and page_key in pages:
                        page=pages[page_key];pages.move_to_end(page_key)
                    else:
                        page=active[active_index]
                        if temporary is None:
                            pages[page_key]=page
                            if len(pages)>2:pages.popitem(last=False)[1].close()
                    width,height=page.get_size()
                    image_key=(source_name,page_index,extra,request['scale'],tuple(request['crop']) if request['crop'] else None)
                    png=images.get(image_key) if temporary is None else None
                    if png is None:
                        if request['reading'] and request['scale'] > .38:
                            quick_scale=.28
                            quick=render_page_image(page,quick_scale,extra)
                            quick_output=QByteArray();quick_buffer=QBuffer(quick_output)
                            quick_buffer.open(QIODevice.OpenModeFlag.WriteOnly)
                            quick.save(quick_buffer,'PNG');quick_buffer.close()
                            if not cancelled.exists():
                                quick_meta={'width':height if extra in (90,270) else width,
                                    'height':width if extra in (90,270) else height,
                                    'scale':quick_scale,'glyphs':[],'annotations':[],
                                    'intermediate':True,'draft':True}
                                atomic_write(folder/('result-'+token+'-draft.bin'),pack(quick_meta,bytes(quick_output)))
                        if cancelled.exists():continue
                        image=render_page_image(page,request['scale'],extra,crop=request['crop'])
                        output=QByteArray();buffer=QBuffer(output);buffer.open(QIODevice.OpenModeFlag.WriteOnly);image.save(buffer,'PNG');buffer.close();png=bytes(output)
                        if temporary is None:images.put(image_key,png,image.width()*image.height())
                    if cancelled.exists():continue
                    if request['reading'] and not cancelled.exists():
                        preview={'width':height if extra in (90,270) else width,'height':width if extra in (90,270) else height,'scale':request['scale'],'glyphs':[],'annotations':[],'intermediate':True}
                        atomic_write(folder/('result-'+token+'-preview.bin'),pack(preview,png))
                    glyphs=[]
                    annotations=[]
                    reading_key = (source_name, page_index, extra)
                    cached = reading_cache.get(reading_key) if temporary is None else None
                    if request['reading'] and cached is not None:
                        glyphs, annotations = cached
                    elif request['reading']:
                        if cancelled.exists():continue
                        try:
                            glyphs=[asdict(g) for g in character_map(active,active_index,max_chars=20000,page=page)[2]]
                        except Exception:
                            glyphs=[]
                        try:
                            annotations=list_review(view_data,active_index,meta['password'] if active is pdf else '')
                        except Exception:
                            annotations=[]
                        for annotation in annotations:annotation['rect']=display_rect(page,annotation['rect'])
                        if extra:
                            for glyph in glyphs+annotations:
                                x,y,w,h=glyph['rect']
                                glyph['rect']= {90:(height-y-h,x,h,w),180:(width-x-w,height-y-h,w,h),270:(y,width-x-w,h,w)}[extra]
                                # The original horizontal baseline is no longer
                                # meaningful in a rotated display coordinate system.
                                if 'baseline' in glyph:glyph['baseline']=None
                        if temporary is None and len(glyphs) <= 20000:
                            reading_cache[reading_key] = (glyphs, annotations)
                            if len(reading_cache) > 4:
                                reading_cache.pop(next(iter(reading_cache)))
                    result={'width':height if extra in (90,270) else width,'height':width if extra in (90,270) else height,'scale':request['scale'],'glyphs':glyphs,'annotations':annotations}
                finally:
                    if page is not None and temporary is not None:page.close()
                    if temporary:temporary.close()
            except Exception as exc:result={'error':str(exc)}
            if not cancelled.exists():
                atomic_write(folder/('result-'+token+'.bin'),pack(result,png))
            cancelled.unlink(missing_ok=True)
    finally:
        for page in pages.values():page.close()
        for _,_,pdf in cache.values():pdf.close()
    return 0
