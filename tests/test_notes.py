from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from meeting_agent import draft_notes


class NotesTests(unittest.TestCase):
    def test_notes_keep_evidence_and_unaddressed_commitments_open(self):
        rows=[{'id':'T00001','start':4,'speaker':'A','role':'participant',
               'text':'We agreed to review the draft.'},
              {'id':'T00002','start':9,'speaker':'B','role':'participant',
               'text':'請增加資源與預算。'},
              {'id':'T00003','start':12,'speaker':'AI','role':'assistant',
               'text':'I will record it.'}]
        with tempfile.TemporaryDirectory() as directory:
            folder=Path(directory)
            draft_notes(folder,rows,[],{'meeting_id':'SYNTHETIC','approved_source_ids':['S1']},'local test')
            note=(folder/'minutes-draft.md').read_text()
            self.assertIn('T00001',note)
            self.assertIn('T00002',note)
            self.assertIn('請增加資源與預算',note)
            self.assertIn('待 Yan 核对',note)
            self.assertNotIn('I will record it.',note)


if __name__=='__main__':unittest.main()
