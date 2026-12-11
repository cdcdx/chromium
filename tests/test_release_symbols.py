import json
from pathlib import Path
import sys
import tempfile
import unittest
import zipfile
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import release_symbols as symbols

class ReleaseSymbolsTests(unittest.TestCase):
 def test_native_symbols_bind_to_the_final_signed_image(self):
  with tempfile.TemporaryDirectory() as temp:
   root=Path(temp);payload=root/'app';payload.mkdir();(payload/'kernel.so').write_bytes(b'stripped image')
   source=root/'symbols';source.mkdir();(source/'kernel.so').write_bytes(b'original image with symbols')
   (source/'native-symbols.json').write_text(json.dumps({'binary':'kernel.so','symbolFile':'kernel.so','originalSha256':symbols.digest(source/'kernel.so')}))
   symbols.bind_native(payload,source)
   symbols.archive(source,root/'symbols.zip',{'os':'linux'}, {'kernel.so':symbols.digest(payload/'kernel.so')},'build')
   with zipfile.ZipFile(root/'symbols.zip') as z:self.assertEqual(z.read('kernel.so'),b'original image with symbols')
   (source/'kernel.so').write_bytes(b'wrong')
   with self.assertRaisesRegex(RuntimeError,'changed'):symbols.archive(source,root/'bad.zip',{}, {'kernel.so':symbols.digest(payload/'kernel.so')},'build')
 def test_symbols_leave_the_install_and_archive_matches_binary_and_symbol_bytes(self):
  with tempfile.TemporaryDirectory() as temp:
   root=Path(temp);payload=root/'app';payload.mkdir();(payload/'NomadBrowser.exe').write_bytes(b'app')
   (payload/'lib.dll').write_bytes(b'dll');(payload/'lib.pdb').write_bytes(b'debug information')
   (payload/'Helpers').mkdir();(payload/'Helpers/tool.PDB').write_bytes(b'upper case PDB')
   metadata=symbols.separate(payload,root/'symbols')
   self.assertFalse(list(payload.rglob('*.pdb')));self.assertFalse((payload/'Helpers/tool.PDB').exists())
   self.assertEqual((payload/'lib.dll').read_bytes(),b'dll')
   identity={'os':'win','variant':'release'};archive=root/'app.symbols.zip'
   files={p.relative_to(payload).as_posix():symbols.digest(p) for p in payload.rglob('*') if p.is_file()}
   symbols.archive(root/'symbols',archive,identity,files,'payload-manifest-hash')
   with zipfile.ZipFile(archive) as z:
    self.assertEqual(set(z.namelist()),{'symbol-manifest.json','lib.pdb','Helpers/tool.PDB'})
    self.assertEqual(z.read('lib.pdb'),b'debug information')
    self.assertEqual(json.loads(z.read('symbol-manifest.json'))['payloadManifestSha256'],'payload-manifest-hash')
   files['lib.dll']='wrong build'
   with self.assertRaisesRegex(RuntimeError,'another browser build'):symbols.archive(root/'symbols',root/'wrong.zip',identity,files,'new')
   self.assertFalse((root/'wrong.zip').exists())
 def test_changed_symbol_is_rejected(self):
  with tempfile.TemporaryDirectory() as temp:
   root=Path(temp);payload=root/'app';payload.mkdir();(payload/'NomadBrowser.exe').write_bytes(b'app');(payload/'app.pdb').write_bytes(b'first')
   symbols.separate(payload,root/'symbols');(root/'symbols/app.pdb').write_bytes(b'wrong')
   with self.assertRaisesRegex(RuntimeError,'changed after build'):symbols.archive(root/'symbols',root/'symbols.zip',{}, {'NomadBrowser.exe':symbols.digest(payload/'NomadBrowser.exe')},'manifest')


class PandaReleaseSymbolsTests(unittest.TestCase):
    def test_archive_binds_panda_entry_without_a_matching_pdb(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            payload = root / 'payload'
            payload.mkdir()
            entry = payload / 'PandaBrowser.exe'
            entry.write_bytes(b'panda launcher')
            pdb = payload / 'Browser.Core.pdb'
            pdb.write_bytes(b'core symbols')

            source = root / 'symbols'
            symbols.separate(payload, source, entrypoint=entry.name)
            self.assertFalse(pdb.exists())

            payload_files = {entry.name: symbols.digest(entry)}
            archive = root / 'panda.symbols.zip'
            symbols.archive(source, archive, {'os': 'win', 'project': 'panda_desktop'},
                            payload_files, 'build-manifest')
            with zipfile.ZipFile(archive) as archived:
                metadata = json.loads(archived.read('symbol-manifest.json'))
                self.assertEqual(metadata['binaries'], payload_files)
                self.assertEqual(archived.read(pdb.name), b'core symbols')
