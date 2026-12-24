import json
from sandbox_test_support import host_permits_sandbox, require_sandbox
from test_reliability import LocalCase


class StrictCliTests(LocalCase):
    def test_strict_mode_respects_host_capability_without_silent_fallback(self):
        marker = self.base / 'started'
        self.add_fake('one', body=f'from pathlib import Path; Path({str(marker)!r}).touch()')
        args = ('ask', str(self.folder), 'inspect', '--to', 'one', '--strict-read-only', '--json')
        preview = self.cli('preview', *args)
        if host_permits_sandbox():
            self.assertEqual(preview.returncode, 0, preview.stderr)
            self.assertTrue(json.loads(preview.stdout)['permissions']['strict']['supported'])
        else:
            for result in (preview, self.cli('run', *args)):
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('refusing', result.stderr)
        self.assertFalse(marker.exists())

    def test_strict_mode_blocks_backend_project_writes_but_allows_scratch(self):
        require_sandbox()
        (self.folder/'protected.txt').write_text('original')
        body='''import json,os,tempfile
from pathlib import Path
with tempfile.TemporaryDirectory() as p: Path(p,'scratch').write_text('ok')
try: Path('protected.txt').write_text('changed'); answer='write permitted'
except PermissionError: answer='write denied'
print(json.dumps({'result':answer,'session_id':'strict-session'}))
'''
        self.add_fake('one',body=body)
        p=self.cli('run','ask',str(self.folder),'inspect','--to','one','--strict-read-only','--json')
        self.assertEqual(p.returncode,0,p.stderr)
        record=json.loads(p.stdout)
        self.assertEqual(record['result']['answer'],'write denied')
        self.assertEqual((self.folder/'protected.txt').read_text(),'original')
        self.assertTrue(record['descriptor']['permissions']['strict']['enabled'])
