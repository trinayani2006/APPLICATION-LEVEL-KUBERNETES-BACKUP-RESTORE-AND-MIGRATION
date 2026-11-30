import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from kube_recover.cli import parser
from kube_recover.util import RecoveryError
from kube_recover.velero_live import wait_completed, volume_evidence, transfer_progress, preflight, velero_demo


class VeleroLiveTests(unittest.TestCase):
    def test_sync_waits_for_real_backup(self):
        k = Mock()
        k.run.side_effect = [b'', b'{"status":{"phase":"InProgress"}}', b'{"status":{"phase":"Completed"}}']
        with tempfile.TemporaryDirectory() as d, patch('kube_recover.velero_live.time.sleep'):
            result = wait_completed(k, 'backup', 'example', Path(d)/'state.json')
            self.assertEqual(result['status']['phase'], 'Completed')
            self.assertEqual(k.run.call_count, 3)

    def test_partial_failure_and_errors_are_rejected(self):
        for status in ({'phase':'PartiallyFailed'}, {'phase':'FailedValidation'}, {'phase':'Completed','errors':1}):
            k = Mock(); k.run.return_value = json.dumps({'status':status}).encode()
            with tempfile.TemporaryDirectory() as d, self.assertRaises(RecoveryError):
                wait_completed(k,'restore','example',Path(d)/'state.json')

    def test_metadata_only_backup_is_rejected(self):
        k = Mock(); k.json.return_value = {'items':[]}
        with tempfile.TemporaryDirectory() as d, self.assertRaises(RecoveryError):
            volume_evidence(k,'podvolumebackups','backup','example',Path(d)/'volumes.json')

    def test_unknown_progress_is_not_fake_zero_or_success(self):
        self.assertIsNone(transfer_progress([])['percent'])
        item={'metadata':{'name':'data'},'status':{'phase':'InProgress','progress':{'bytesDone':25,'totalBytes':100}}}
        self.assertEqual(transfer_progress([item])['percent'],25)

    def test_preflight_requires_readonly_target_and_shared_bucket(self):
        def cluster(bucket, mode):
            k=Mock(); k.context='test'
            k.json.return_value={'status':{'phase':'Available'},'spec':{'provider':'aws','objectStorage':{'bucket':bucket},'accessMode':mode}}
            return k
        preflight(cluster('same','ReadWrite'),cluster('same','ReadOnly'))
        for target in (cluster('different','ReadOnly'), cluster('same','ReadWrite')):
            with self.assertRaises(RecoveryError): preflight(cluster('same','ReadWrite'),target)

    def test_demo_refuses_reused_evidence_or_same_context(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(RecoveryError): velero_demo('same','same','s','t','image',d)
            (Path(d)/'existing.json').write_text('{}')
            with self.assertRaises(RecoveryError): velero_demo('source','target','s','t','image',d)

    def test_cli_exposes_explicit_cluster_inputs(self):
        args=parser().parse_args(['velero-demo','--source-context','a','--target-context','b',
            '--source-class','standard','--target-class','standard','--output','runs/velero'])
        self.assertEqual(args.command,'velero-demo')
        self.assertEqual(args.probes,100)
