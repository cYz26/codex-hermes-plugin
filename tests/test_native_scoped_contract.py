import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class NativeScopedContractTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("HERMES_LEARNING_NATIVE_SOURCE"), "Requires the scoped native runtime")
    def test_skill_threshold_preserves_native_prompt_and_denies_memory_at_dispatch(self):
        root = Path(__file__).resolve().parents[1]
        source = Path(os.environ["HERMES_LEARNING_NATIVE_SOURCE"])
        if not (source / "agent/shared_learning_scope.py").is_file():
            self.skipTest("This historical adapter predates scoped storage")
        with tempfile.TemporaryDirectory() as temporary:
            result = subprocess.run([sys.executable, "-I", "-B", str(root / "probes/scoped_contract.py"),
                "--source", str(source), "--workspace", str(Path(temporary) / "skill-only"), "--skill-only"],
                capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout[-4000:] + result.stderr[-2500:])
            self.assertTrue(json.loads(result.stdout.strip().splitlines()[-1])["passed"])

    @unittest.skipUnless(os.environ.get('HERMES_LEARNING_NATIVE_SOURCE'), 'Runs in the verified native candidate gate')
    def test_native_curator_merge_publish_recall_and_restore(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temporary:
            result = subprocess.run([sys.executable, '-I', '-B', str(root/'probes/native_lifecycle.py'),
                '--source', os.environ['HERMES_LEARNING_NATIVE_SOURCE'], '--workspace', str(Path(temporary)/'lifecycle')],
                capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout[-6000:]+result.stderr[-3000:])
            self.assertTrue(json.loads(result.stdout.strip().splitlines()[-1])['passed'])

    @unittest.skipUnless(os.environ.get("HERMES_LEARNING_NATIVE_SOURCE"), "Runs in the verified native candidate gate")
    def test_automatic_feedback_learning_sidechat_and_routed_budget_contracts(self):
        root=Path(__file__).resolve().parents[1]
        for flags in ([],['--sidechat'],['--routed']):
            with self.subTest(flags=flags),tempfile.TemporaryDirectory() as temporary:
                result=subprocess.run([sys.executable,'-I','-B',str(root/'probes/feedback_learning.py'),
                    '--source',os.environ['HERMES_LEARNING_NATIVE_SOURCE'],'--workspace',str(Path(temporary)/'feedback'),*flags],
                    capture_output=True,text=True,timeout=180)
                self.assertEqual(result.returncode,0,result.stdout[-5000:]+result.stderr[-2500:])
                self.assertTrue(json.loads(result.stdout.strip().splitlines()[-1])['passed'])
    @unittest.skipUnless(os.environ.get("HERMES_LEARNING_NATIVE_SOURCE"), "Runs in the verified native candidate gate")
    def test_explicit_refine_and_material_batches_use_native_writes_and_publication(self):
        root=Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temporary:
            result=subprocess.run([sys.executable,"-I","-B",str(root/"probes/scoped_contract.py"),
                "--source",os.environ["HERMES_LEARNING_NATIVE_SOURCE"],"--workspace",str(Path(temporary)/"active"),
                "--explicit"],capture_output=True,text=True,timeout=180)
            self.assertEqual(result.returncode,0,result.stdout[-6000:]+result.stderr[-3000:])
            outcome = json.loads(result.stdout.strip().splitlines()[-1])
            self.assertTrue(outcome["passed"])
            self.assertEqual(outcome["summary_review_requests"], 2)
            self.assertGreater(outcome["requests"], outcome["summary_review_requests"])

    @unittest.skipUnless(os.environ.get("HERMES_LEARNING_NATIVE_SOURCE"), "Runs in the verified native candidate gate")
    def test_enterprise_scope_shares_internally_and_revokes_on_model_change(self):
        root=Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temporary:
            result=subprocess.run([sys.executable,"-I","-B",str(root/"probes/scoped_contract.py"),
                                   "--source",os.environ["HERMES_LEARNING_NATIVE_SOURCE"],"--workspace",str(Path(temporary)/"scope"),
                                   "--enterprise"],capture_output=True,text=True,timeout=120)
            self.assertEqual(result.returncode,0,result.stdout[-6000:]+result.stderr[-3000:])
            self.assertTrue(json.loads(result.stdout.strip().splitlines()[-1])["passed"])

    @unittest.skipUnless(os.environ.get("HERMES_LEARNING_NATIVE_SOURCE"), "Runs in the verified native candidate gate")
    def test_real_native_fork_and_tools_preserve_admission_scope(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary)/"scope"
            process = subprocess.run([sys.executable,"-I","-B",str(root/"probes/scoped_contract.py"),
                                      "--source",os.environ["HERMES_LEARNING_NATIVE_SOURCE"],"--workspace",str(workspace)],
                                     capture_output=True,text=True,timeout=120)
            self.assertEqual(process.returncode,0,process.stdout[-6000:]+process.stderr[-3000:])
            result = json.loads(process.stdout.strip().splitlines()[-1])
            self.assertTrue(result["passed"])
