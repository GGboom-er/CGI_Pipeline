"""Run the actual manager functions in isolated PowerShell; never start a service."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


MANAGER = Path(__file__).resolve().parents[1] / 'bin/manage_mcp_http.ps1'
POWERSHELL = shutil.which('pwsh')


def quote(value):
    return "'" + str(value).replace("'", "''") + "'"


@unittest.skipUnless(os.name == 'nt' and POWERSHELL, 'Windows PowerShell 7 required')
class MetadataGuardTests(unittest.TestCase):
    def case(self, *, action='stop', listener=None, owner='alive', reason='metadata_server_path_mismatch',
             metadata='valid', valid=False, second_valid=True):
        with tempfile.TemporaryDirectory(prefix='cgi_metadata_guard_') as temporary:
            directory = Path(temporary)
            pid_file = directory / 'service.pid'
            if metadata == 'valid':
                pid_file.write_text(json.dumps({'pid': 424242, 'port': 49999,
                    'creation_time': '2026-01-01T00:00:00Z', 'server_path': 'old_release/server.py'}), encoding='utf-8')
            elif metadata == 'malformed':
                pid_file.write_text('{unreadable-json', encoding='utf-8')
            elif metadata == 'invalid_pid':
                pid_file.write_text(json.dumps({'pid': 'not-a-pid', 'port': 49999,
                    'creation_time': '2026-01-01T00:00:00Z', 'server_path': 'server.py'}), encoding='utf-8')
            elif metadata != 'missing':
                raise ValueError(metadata)
            original = pid_file.read_bytes() if pid_file.exists() else None
            script = f'''
$ErrorActionPreference='Stop'
$tokens=$null;$errors=$null
$ast=[Management.Automation.Language.Parser]::ParseFile({quote(MANAGER)},[ref]$tokens,[ref]$errors)
if($errors.Count){{throw 'Manager parse failed'}}
foreach($definition in $ast.EndBlock.Statements){{
    if($definition -is [Management.Automation.Language.FunctionDefinitionAst]){{
        Invoke-Expression $definition.Extent.Text
    }}
}}
$PidFile={quote(pid_file)};$Port=49999;$Endpoint='http://127.0.0.1:49999/mcp'
$RuntimeDir={quote(directory)};$LogDir={quote(directory)}
$InitialProtocolCutoverReceipt='';$script:identityCalls=0;$script:stopCalls=0
$script:presence={quote(owner)};$script:listener={('$null' if listener is None else int(listener))}
$fixtureProcess=[pscustomobject]@{{Id=424242;StartTime=[datetime]'2026-01-01T00:00:00Z'}}
function Get-ManagedIdentity {{
    param([switch]$RequireListener,[switch]$AllowRepositoryRelocation)
    $script:identityCalls++
    $isValid=${str(valid).lower()}
    if($script:identityCalls -gt 1 -and -not ${str(second_valid).lower()}){{$isValid=$false}}
    return [pscustomobject]@{{valid=$isValid;exists=(Test-Path -LiteralPath $PidFile);
        reason={quote(reason)};metadata=[pscustomobject]@{{pid=424242}};process=$fixtureProcess;
        repository_relocation=$false;legacy_module_entry=$false;managed_server_path='old_release/server.py'}}
}}
function Get-ListenerPid {{return $script:listener}}
function Get-Process {{
    param([int]$Id,$ErrorAction)
    if($script:presence -eq 'missing'){{Write-Error 'No such process' -Category ObjectNotFound -ErrorId NoProcessFoundForGivenId -ErrorAction Stop}}
    if($script:presence -eq 'unknown'){{Write-Error 'Access unavailable' -Category PermissionDenied -ErrorAction Stop}}
    return [pscustomobject]@{{Id=$Id}}
}}
function Get-ServiceState {{return [pscustomobject]@{{status='STOPPED';server_match=$false}}}}
function Resolve-PythonPath {{throw 'START_DISPATCH'}}
function Stop-HttpServiceCooperatively {{param($Identity)
    $script:stopCalls++;$script:listener=$null
    return [pscustomobject]@{{status='COMPLETED';detail='fixture verified exit'}}
}}
try {{
    $response=if({quote(action)} -eq 'stop'){{Stop-ManagedService}}else{{Start-ManagedService}}
    $errorText=$null
}}catch{{$response=$null;$errorText=$_.Exception.Message}}
@{{error=$errorText;response=$response;stop_calls=$script:stopCalls;
  metadata_exists=(Test-Path -LiteralPath $PidFile)}}|ConvertTo-Json -Depth 5 -Compress
'''
            script_path = directory / 'case.ps1'
            script_path.write_text(script, encoding='utf-8')
            result = subprocess.run([str(POWERSHELL), '-NoProfile', '-NonInteractive', '-File', str(script_path)],
                                    capture_output=True, text=True, timeout=15,
                                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            self.assertEqual(result.returncode, 0, result.stderr)
            data = json.loads(result.stdout)
            data['unchanged'] = pid_file.exists() and pid_file.read_bytes() == original
            return data

    def test_stop_path_mismatch_preserves_live_listener_metadata(self):
        data = self.case(listener=424242)
        self.assertIsNotNone(data['error'])
        self.assertEqual(data['stop_calls'], 0)
        self.assertTrue(data['unchanged'])

    def test_stop_creation_time_mismatch_preserves_metadata(self):
        data = self.case(listener=424242, reason='metadata_creation_time_mismatch')
        self.assertIsNotNone(data['error'])
        self.assertTrue(data['unchanged'])

    def test_stop_live_but_not_listening_preserves_metadata(self):
        data = self.case(reason='metadata_process_not_listening')
        self.assertIsNotNone(data['error'])
        self.assertTrue(data['unchanged'])

    def test_start_path_mismatch_without_listener_does_not_erase_live_owner(self):
        data = self.case(action='start')
        self.assertNotEqual(data['error'], 'START_DISPATCH')
        self.assertTrue(data['unchanged'])

    def test_stop_unknown_process_state_preserves_metadata(self):
        data = self.case(owner='unknown', reason='metadata_process_missing')
        self.assertIsNotNone(data['error'])
        self.assertTrue(data['unchanged'])

    def test_start_unknown_process_state_preserves_metadata(self):
        data = self.case(action='start', owner='unknown', reason='metadata_process_missing')
        self.assertNotEqual(data['error'], 'START_DISPATCH')
        self.assertTrue(data['unchanged'])

    def test_malformed_metadata_is_not_assumed_dead(self):
        for action in ('stop', 'start'):
            with self.subTest(action=action):
                data = self.case(action=action, metadata='malformed')
                self.assertTrue(data['unchanged'])

    def test_invalid_pid_is_not_assumed_dead(self):
        data = self.case(metadata='invalid_pid')
        self.assertTrue(data['unchanged'])

    def test_dead_pid_metadata_is_removed_without_process_stop(self):
        data = self.case(owner='missing', reason='metadata_process_missing')
        self.assertIsNone(data['error'])
        self.assertFalse(data['metadata_exists'])
        self.assertEqual(data['stop_calls'], 0)

    def test_no_metadata_and_no_listener_remains_a_noop(self):
        data = self.case(metadata='missing')
        self.assertIsNone(data['error'])
        self.assertFalse(data['metadata_exists'])

    def test_listener_is_never_stopped_or_forgotten_even_when_recorded_owner_is_dead(self):
        data = self.case(listener=77777, owner='missing', reason='metadata_process_missing')
        self.assertIsNotNone(data['error'])
        self.assertTrue(data['unchanged'])
        self.assertEqual(data['stop_calls'], 0)

    def test_confirmed_shutdown_removes_metadata_after_stop(self):
        data = self.case(valid=True, listener=424242)
        self.assertIsNone(data['error'])
        self.assertEqual(data['stop_calls'], 1)
        self.assertFalse(data['metadata_exists'])

    def test_identity_change_before_shutdown_preserves_metadata(self):
        data = self.case(valid=True, second_valid=False, listener=424242)
        self.assertIsNotNone(data['error'])
        self.assertEqual(data['stop_calls'], 0)
        self.assertTrue(data['unchanged'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
