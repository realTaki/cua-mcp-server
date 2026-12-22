"""Synthetic owner-approved lease tests; no production credentials or network."""
import runpy
import sys
import types
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import patch

stub = types.ModuleType('fastmcp')
stub.Client = None
with patch.dict(sys.modules, {'fastmcp': stub}):
    ns = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'diagnostics/server.py'))
allowed = ns['allowed']
validate = ns['validate_test1_renewal']
DAY = 86400

class RenewalTests(unittest.TestCase):
    def setUp(self):
        self.header = Message()
        self.header['Authorization'] = 'Bearer ' + 'A' * 43
        self.state = {'sha256': ns['hashlib'].sha256(('A' * 43).encode()).hexdigest(),
                      'issued_at': 1000, 'expires_at': 1900,
                      'renewal': {'profile':'test1','authorized_at':3000,'expires_at':3000+30*DAY}}

    def auth(self, now=3001, **kwargs):
        with patch.dict(allowed.__globals__, {'configured_json': lambda *a, **k:self.state}):
            return allowed(self.header, 'unused', now, **kwargs)

    def test_owner_renewal_explicit_only(self):
        self.assertFalse(self.auth())
        self.assertTrue(self.auth(test1_renewal=True))
        self.assertFalse(self.auth(2999,test1_renewal=True))
        self.assertTrue(self.auth(3000+30*DAY-1,test1_renewal=True))
        self.assertFalse(self.auth(3000+30*DAY,test1_renewal=True))
        self.assertEqual((self.state['issued_at'],self.state['expires_at']),(1000,1900))

    def test_no_unscoped_or_unbounded_renewal(self):
        self.assertFalse(self.auth(test1_renewal=True,audience='https://example.invalid/ten'))
        self.state['renewal']['expires_at'] += 1
        self.assertFalse(self.auth(test1_renewal=True))
        self.state['renewal']['expires_at'] -= 1
        self.state['renewal']['profile'] = 'ten'
        self.assertFalse(self.auth(test1_renewal=True))

    def test_absent_or_wrong_key_and_deleted_verifier(self):
        self.header.replace_header('Authorization','Bearer '+'B'*43)
        self.assertFalse(self.auth(test1_renewal=True))
        self.header = Message()
        self.assertFalse(self.auth(test1_renewal=True))
        self.header['Authorization'] = 'Bearer '+'A'*43
        with patch.dict(allowed.__globals__, {'configured_json': lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError())}):
            self.assertFalse(allowed(self.header,'unused',3001,test1_renewal=True))

    def test_default_legacy_cap_still_strict(self):
        self.state.pop('renewal')
        self.assertFalse(self.auth(3001,test1_renewal=True))
        self.assertTrue(self.auth(1001))
        self.state['expires_at'] = 1000+30*DAY
        self.assertFalse(self.auth(1001,test1_renewal=True))

    def test_only_readonly_two_repos(self):
        hosts={'p':'p','y':'y'}; repos={'p':{'label':'a'},'y':{'label':'b'}}
        validate(True,'/workbench-readonly/mcp',hosts,repos,None)
        for route,h,r,project in [('/mcp',hosts,repos,None),('/workbench-readonly/mcp',hosts,repos,{}),('/workbench-readonly/mcp',hosts,{},None)]:
            with self.assertRaises(ValueError): validate(True,route,h,r,project)
