import base64, io, re, zipfile
from xml.etree import ElementTree as ET
from .contracts import ContractError, parse_transcript

def extract_file(data, *, document=False):
    try:
        if data.get('synthetic') is not True or not isinstance(data.get('content'),str):
            raise ValueError
        raw=base64.b64decode(data['content'],validate=True)
        if len(raw)>2*1024**2:
            raise ContractError('Размер файла превышает 2 МБ.')
        ext=str(data.get('ext')).lower()
        if ext=='pdf':
            from .pdf_import import read_pdf
            text=read_pdf(raw, document=document)
        elif ext=='docx':
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                info=archive.getinfo('word/document.xml')
                if info.file_size>4*1024**2:
                    raise ValueError
                xml=archive.read(info).decode('utf-8-sig')
                if '<!DOCTYPE' in xml or '<!ENTITY' in xml:
                    raise ValueError
                tree=ET.fromstring(xml)
                w='{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
                text='\n'.join(''.join((n.text or '') if n.tag==w+'t' else '\n' if n.tag==w+'br' else ' ' if n.tag==w+'tab' else '' for n in p.iter()) for p in tree.iter(w+'p'))
        elif ext in (('txt','md') if document else ('txt','md','vtt','srt')):
            try: text=raw.decode('utf-8-sig')
            except UnicodeDecodeError: text=raw.decode('cp1251')
            if ext in ('srt','vtt'):
                lines=[]
                for block in re.split(r'\n\s*\n',text.replace('\r','').strip()):
                    rows=block.splitlines()
                    for i,row in enumerate(rows):
                        if '-->' in row:
                            body=' '.join(rows[i+1:])
                            body=re.sub(r'<v ([^>]+)>',r'\1: ',body)
                            lines.append(re.sub('<[^>]*>','',body))
                            break
                text='\n'.join(lines)
        else: raise ValueError
        text=text.strip().replace('\r\n','\n')
        if document:
            from .attachments import validate_text
            text=validate_text(text)
        else:
            parse_transcript(text)
        return text
    except ContractError: raise
    except Exception:
        raise ContractError('Не удалось прочитать файл. Проверьте формат или сохраните расшифровку в TXT UTF-8.') from None
