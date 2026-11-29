import contextlib, datetime, io, json, os, tempfile, unittest
from pathlib import Path
from interaction_log import InteractionLog, main, redact

class InteractionMigrationTests(unittest.TestCase):
    def test_jsonl_permissions_retention_and_openid_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            log=InteractionLog(tmp,max_bytes=100000)
            log.append({'event':'finish','user_openid':'synthetic-openid','result':'sent','secret':'do-not-log'})
            f=next(Path(tmp).glob('*.jsonl'))
            self.assertEqual(Path(tmp).stat().st_mode&0o777,0o700)
            self.assertEqual(f.stat().st_mode&0o777,0o600)
            row=json.loads(f.read_text())
            self.assertEqual(row['user_openid'],'synthetic-openid')
            self.assertEqual(row['secret'],'[REDACTED]')
            self.assertNotIn('qq_number',row)
    def test_cli_filters_interaction_timeline(self):
        with tempfile.TemporaryDirectory() as tmp:
            log=InteractionLog(tmp)
            for event,status in (('start',''),('send','sent'),('finish','answered')):
                log.append({'event':event,'timestamp':'2026-11-04T12:00:00+00:00','interaction_id':'ix-1',
                            'message_id':'ix-1','group_openid':'group-1','status':status,'result':'answered'})
            output=io.StringIO()
            with contextlib.redirect_stdout(output):
                main(['--dir',tmp,'--from-date','2026-11-04','--to-date','2026-11-04',
                      '--interaction-id','ix-1','--group-id','group-1','--status','sent'])
            rows=[json.loads(line) for line in output.getvalue().splitlines()]
            self.assertEqual(len(rows),1)
            self.assertEqual((rows[0]['event'],rows[0]['status']),('send','sent'))

    def test_authorization_and_loaded_secret_redaction(self):
        self.assertNotIn('mock-token',json.dumps(redact({'text':'Authorization: Bearer mock-token'})))
        with tempfile.TemporaryDirectory() as tmp:
            log=InteractionLog(tmp)
            log.redaction_secrets=['loaded-client-secret-123']
            log.append({'event':'start','original_text':'paste loaded-client-secret-123 here'})
            row=json.loads(next(Path(tmp).glob('*.jsonl')).read_text())
            self.assertNotIn('loaded-client-secret-123',row['original_text'])
            self.assertIn('[REDACTED]',row['original_text'])

if __name__=='__main__': unittest.main()
