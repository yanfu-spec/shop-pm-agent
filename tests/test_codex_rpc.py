import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import codex_rpc


FAKE = '''
import json,sys,time
mode=sys.argv[1]
def send(value):print(json.dumps(value),flush=True)
for line in sys.stdin:
 q=json.loads(line);method=q['method']
 if method=='initialized':continue
 if method=='initialize':result={}
 elif method=='thread/start':result={'thread':{'id':'synthetic-thread','ephemeral':mode!='persistent'}}
 elif method=='turn/start':result={'turn':{'id':'synthetic-turn'}}
 else:raise RuntimeError('unexpected method')
 send({'id':q['id'],'result':result})
 if method=='turn/start':
  send({'method':'item/started','params':{'threadId':'synthetic-thread','item':{'type':'userMessage'}}})
  if mode=='stall':time.sleep(30)
  if mode=='tool':send({'method':'item/started','params':{'item':{'type':'commandExecution'}}})
  answer={'action':'answer','answer':'Weekdays only.','citations':['F-SYNTHETIC']}
  send({'method':'item/completed','params':{'threadId':'synthetic-thread','item':{'type':'agentMessage','text':json.dumps(answer)}}})
  send({'method':'turn/completed','params':{'threadId':'synthetic-thread','turn':{'id':'synthetic-turn','status':'failed' if mode=='failed' else 'completed'}}})
'''


class CodexRPCTests(unittest.TestCase):
    def invoke(self, mode, cancel=None, timeout=2):
        def command(directory):
            (directory/'instructions.txt').write_text('Synthetic text-only instructions')
            return [sys.executable,'-u','-c',FAKE,mode]
        with patch('codex_rpc.app_command',side_effect=command), \
             patch('codex_rpc.codex_settings',return_value=('openai','synthetic-model',None)):
            return codex_rpc.generate([{'role':'system','content':'Synthetic evidence only.'},
                {'role':'user','content':'Which weekdays?'}],timeout,cancel)

    def test_completed_ephemeral_response_is_returned(self):
        self.assertEqual(self.invoke('good')['answer'],'Weekdays only.')

    def test_tools_failed_turn_and_persistent_thread_are_rejected(self):
        for mode in ['tool','failed','persistent']:
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                self.invoke(mode)

    def test_cancel_and_timeout_stop_only_the_owned_subprocess(self):
        original=subprocess.Popen
        for cancelled in [True,False]:
            processes=[];event=threading.Event()
            def create(*args,**kwargs):
                process=original(*args,**kwargs);processes.append(process);return process
            timer=threading.Timer(0.15,event.set) if cancelled else None
            if timer:timer.start()
            started=time.monotonic()
            try:
                with patch('codex_rpc.subprocess.Popen',side_effect=create),self.assertRaises((RuntimeError,TimeoutError)):
                    self.invoke('stall',event,timeout=0.3)
            finally:
                if timer:timer.cancel()
            self.assertLess(time.monotonic()-started,2)
            self.assertTrue(processes and all(process.poll() is not None for process in processes))

    def test_global_internal_mcp_definitions_are_disabled_without_reading_auth(self):
        with tempfile.TemporaryDirectory() as temp:
            directory=Path(temp)
            (directory/'config.toml').write_text('[mcp_servers.internal]\ntype="desktop_internal"\n')
            (directory/'auth.json').write_text('SYNTHETIC_CREDENTIAL_MUST_NOT_APPEAR')
            with patch.dict(os.environ,{'CODEX_HOME':temp}),patch('codex_rpc.codex_command',return_value=[
                'codex','exec','--ignore-user-config','--config','approval_policy="never"','--disable','shell_tool','-']):
                command=codex_rpc.app_command(directory)
            text=' '.join(command)
            self.assertIn('app-server',command)
            self.assertIn('mcp_servers={}',command)
            self.assertIn('mcp_servers."internal"={command="/usr/bin/false",enabled=false}',command)
            self.assertNotIn('desktop_internal',text)
            self.assertNotIn('SYNTHETIC_CREDENTIAL',text)


if __name__=='__main__':unittest.main()
