#!/usr/bin/env python
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from apebind.backends.node import NodeGenerator
from apebind.schema import SchemaCodec


NODE = shutil.which('node')
NPM = shutil.which('npm')
pytestmark = pytest.mark.skipif(NODE is None, reason='Node.js is not installed')


def generate_fixture(tmp_path: Path, fixture_ape_path: Path) -> Path:
    project_root = Path(__file__).resolve().parents[3]
    spec = SchemaCodec().load(project_root / 'examples' / 'fixture.apebind.yaml')
    output_directory = tmp_path / 'generated-node'
    NodeGenerator().generate(spec, fixture_ape_path, output_directory)
    return output_directory


def run_node(project: Path, source: str, environment=None):
    return subprocess.run(
        [NODE, '--input-type=module', '-e', source],
        cwd=project,
        env=environment,
        check=True,
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        timeout=30,
    )


def test_node_backend_generates_dependency_free_esm_project(
    tmp_path: Path,
    fixture_ape_path: Path,
):
    output_directory = generate_fixture(tmp_path, fixture_ape_path)
    package = json.loads((output_directory / 'package.json').read_text(encoding='utf-8'))

    assert package['type'] == 'module'
    assert 'dependencies' not in package
    assert package['main'] == './src/index.js'
    assert package['types'] == './src/index.d.ts'
    assert (output_directory / 'src' / 'bin' / 'fixture.com').is_file()

    source_directory = output_directory / 'src'
    host = (source_directory / '_host_node.js').read_text(encoding='utf-8')
    client = (source_directory / 'client.js').read_text(encoding='utf-8')
    operations = (source_directory / '_operations.js').read_text(encoding='utf-8')
    binary_sha256 = hashlib.sha256(fixture_ape_path.read_bytes()).hexdigest()

    assert 'windowsHide: false' in host
    assert 'statSync(this._binaryPath).mode & 0o111' in host
    assert '\n\n\nexport async function' not in client
    assert f"BINARY_SHA256 = '{binary_sha256}'" in operations


def test_node_backend_keeps_runtime_and_operations_platform_neutral(
    tmp_path: Path,
    fixture_ape_path: Path,
):
    output_directory = generate_fixture(tmp_path, fixture_ape_path)
    source_directory = output_directory / 'src'

    for module_name in ('_runtime.js', '_operations.js'):
        source = (source_directory / module_name).read_text(encoding='utf-8')
        imports = [line for line in source.splitlines() if line.startswith('import ')]

        assert all("from './" in line for line in imports), (module_name, imports)
        assert re.search(r'(?<![\w.])process\.\w', source) is None, module_name
        assert 'Buffer' not in source, module_name


def test_node_binding_runs_on_a_web_stream_host(
    tmp_path: Path,
    fixture_ape_path: Path,
):
    """A host whose streams are WHATWG ReadableStreams, as a browser host provides."""
    output_directory = generate_fixture(tmp_path, fixture_ape_path)
    completed = run_node(
        output_directory,
        """
import { spawn } from 'node:child_process';
import { Readable } from 'node:stream';
import { fileURLToPath } from 'node:url';
import { NodeAPEHost } from './src/_host_node.js';
import { BINARY_URL, createBinding } from './src/_operations.js';

class WebStreamChild {
  constructor(child) {
    this._child = child;
    this._streams = {
      stdout: Readable.toWeb(child.stdout),
      stderr: Readable.toWeb(child.stderr),
    };
    this.exited = new Promise((resolve) => {
      child.once('exit', (code, signal) => resolve({ code, signal }));
    });
  }

  get pid() {
    return this._child.pid;
  }

  get stdout() {
    return this._streams.stdout;
  }

  get stderr() {
    return this._streams.stderr;
  }

  get exitCode() {
    return this._child.exitCode;
  }

  kill(signal) {
    this._child.kill(signal);
  }

  collectText(streamName) {
    const [collected, exposed] = this._streams[streamName].tee();
    this._streams[streamName] = exposed;
    const chunks = [];
    const decoder = new TextDecoder();
    void (async () => {
      for await (const chunk of collected) {
        chunks.push(decoder.decode(chunk, { stream: true }));
      }
    })();
    return () => chunks.join('');
  }

  discardStdout() {
    void this._streams.stdout.cancel();
  }

  pipeInput() {
    throw new Error('input is not used by this test');
  }

  isClosedInputError() {
    return false;
  }

  releaseInput() {}
}

class WebStreamHost extends NodeAPEHost {
  spawn(argv, options) {
    const launch = this._launchCommand(argv);
    return new WebStreamChild(spawn(launch.command, launch.args, {
      env: this.environment(options.envUnset),
      stdio: ['ignore', 'pipe', 'pipe'],
    }));
  }
}

const binding = createBinding(new WebStreamHost(fileURLToPath(BINARY_URL)));
const session = await binding.serve({ message: 'web' });
const link = session.result;
await session.stop();

console.log(JSON.stringify({
  echo: await binding.echo({ text: ['through', 'web'] }),
  link,
  returnCode: session.returnCode,
}));
""",
    )

    assert json.loads(completed.stdout) == {
        'echo': 'through web',
        'link': 'https://example.test/web',
        'returnCode': 0,
    }


def test_node_backend_runs_oneshot_json_raw_and_persistent_operations(
    tmp_path: Path,
    fixture_ape_path: Path,
):
    output_directory = generate_fixture(tmp_path, fixture_ape_path)
    completed = run_node(
        output_directory,
        """
import { echo, jsonValue, raw, serve } from './src/index.js';
const values = {};
values.echo = await echo({ text: ['hello', 'world'], upper: true, repeat: 1 });
values.single = await echo({ text: 'single', verbose: true });
values.json = await jsonValue({ value: 'value' });
values.raw = (await raw(['echo', 'raw'])).stdout.trim();
const session = await serve({ message: 'ready' });
values.link = session.result;
values.runningBeforeStop = session.running;
await session.stop();
values.runningAfterStop = session.running;
values.returnCode = session.returnCode;
console.log(JSON.stringify(values));
""",
    )
    values = json.loads(completed.stdout)
    assert values == {
        'echo': 'HELLO WORLD',
        'single': 'single',
        'json': 'value',
        'raw': 'raw',
        'link': 'https://example.test/ready',
        'runningBeforeStop': True,
        'runningAfterStop': False,
        'returnCode': 0,
    }


def test_node_runtime_sends_raw_oneshot_input(
    tmp_path: Path,
    fixture_ape_path: Path,
):
    output_directory = generate_fixture(tmp_path, fixture_ape_path)
    completed = run_node(
        output_directory,
        """
import { NodeAPEHost } from './src/_host_node.js';
import { APEClient } from './src/_runtime.js';
const client = new APEClient(new NodeAPEHost(process.execPath), {});
const result = await client.raw(
  ['-e', 'process.stdin.pipe(process.stdout)'],
  { input: 'raw input' },
);
console.log(result.stdout);
""",
    )

    assert completed.stdout.strip() == 'raw input'


def test_node_runtime_streams_stdout_without_capturing_and_handles_early_stdin_exit(
    tmp_path: Path,
    fixture_ape_path: Path,
):
    output_directory = generate_fixture(tmp_path, fixture_ape_path)
    completed = run_node(
        output_directory,
        """
import { Readable } from 'node:stream';
import { NodeAPEHost } from './src/_host_node.js';
import { ProcessSession } from './src/_runtime.js';

const host = new NodeAPEHost(process.execPath);
const outputChild = host.spawn(['-e', 'process.stdout.write(Buffer.alloc(1024 * 1024, 255))']);
const outputSession = new ProcessSession(
  host,
  outputChild,
  ['output'],
  { captureStdout: false },
);
const chunks = [];

for await (const chunk of outputSession.iterStdout()) {
  chunks.push(chunk);
}

await outputSession.wait();

const source = Readable.from((async function* generate() {
  while (true) {
    yield Buffer.alloc(64 * 1024);
  }
})());
const inputChild = host.spawn(
  ['-e', 'process.stdin.destroy(); setTimeout(() => process.exit(0), 10)'],
  { input: true },
);
const inputSession = new ProcessSession(host, inputChild, ['input']);
inputSession._attachInput(source);
await inputSession.wait();

console.log(JSON.stringify({
  bytes: Buffer.concat(chunks).length,
  stdout: outputSession._stdoutText(),
  processResultStdout: outputSession.processResult?.stdout,
  sourceDestroyed: source.destroyed,
}));
""",
    )
    values = json.loads(completed.stdout)
    assert values == {
        'bytes': 1024 * 1024,
        'stdout': '',
        'processResultStdout': '',
        'sourceDestroyed': True,
    }


def test_node_backend_surfaces_process_error_and_timeout(
    tmp_path: Path,
    fixture_ape_path: Path,
):
    output_directory = generate_fixture(tmp_path, fixture_ape_path)
    completed = run_node(
        output_directory,
        """
import { APEProcessError, APETimeoutError, raw } from './src/index.js';
const values = {};
try {
  await raw(['fail', '--code', '9']);
} catch (error) {
  values.processError = error instanceof APEProcessError;
  values.returnCode = error.result.returnCode;
  values.stderr = error.result.stderr.includes('requested failure');
}
try {
  await raw(['serve', '--json', 'timeout-result.json'], { timeoutSeconds: 0.05 });
} catch (error) {
  values.timeoutError = error instanceof APETimeoutError;
}
console.log(JSON.stringify(values));
""",
    )
    values = json.loads(completed.stdout)
    assert values == {
        'processError': True,
        'returnCode': 9,
        'stderr': True,
        'timeoutError': True,
    }


def test_node_backend_unsets_configured_environment(
    tmp_path: Path,
    fixture_ape_path: Path,
):
    output_directory = generate_fixture(tmp_path, fixture_ape_path)
    environment = dict(os.environ)
    environment['APEBIND_TEST_SECRET'] = 'hidden'
    completed = run_node(
        output_directory,
        """
import { NodeAPEHost } from './src/_host_node.js';
import { APEClient } from './src/_runtime.js';
const client = new APEClient(
  new NodeAPEHost(process.execPath),
  {},
  { env_unset: ['APEBIND_TEST_SECRET'] },
);
const result = await client.raw(['-e', 'console.log(process.env.APEBIND_TEST_SECRET ?? "unset")']);
console.log(result.stdout.trim());
""",
        environment,
    )
    assert completed.stdout.strip() == 'unset'


def test_node_backend_creates_client_with_private_environment_overrides(
    tmp_path: Path,
    fixture_ape_path: Path,
):
    output_directory = generate_fixture(tmp_path, fixture_ape_path)
    completed = run_node(
        output_directory,
        """
import { createClient } from './src/index.js';
const client = createClient({ environment: { APEBIND_TEST_CLIENT: 'enabled' } });
const environment = client.client.host.environment();
console.log(JSON.stringify({
  client: environment.APEBIND_TEST_CLIENT,
  process: process.env.APEBIND_TEST_CLIENT ?? null,
}));
""",
    )

    assert json.loads(completed.stdout) == {
        'client': 'enabled',
        'process': None,
    }


@pytest.mark.skipif(NPM is None, reason='npm is not installed')
def test_node_backend_npm_pack_installs_and_runs(
    tmp_path: Path,
    fixture_ape_path: Path,
):
    output_directory = generate_fixture(tmp_path, fixture_ape_path)
    pack_directory = tmp_path / 'packed'
    pack_directory.mkdir()
    packed = subprocess.run(
        [NPM, 'pack', '--pack-destination', str(pack_directory)],
        cwd=output_directory,
        check=True,
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        timeout=60,
    )
    tarball = pack_directory / packed.stdout.strip().splitlines()[-1]
    consumer = tmp_path / 'consumer'
    consumer.mkdir()
    subprocess.run(
        [NPM, 'init', '-y'],
        cwd=consumer,
        check=True,
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
    )
    subprocess.run(
        [
            NPM,
            'install',
            '--ignore-scripts',
            '--no-audit',
            '--no-fund',
            str(tarball),
        ],
        cwd=consumer,
        check=True,
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        timeout=60,
    )
    completed = run_node(
        consumer,
        """
import { echo } from 'fixturebind';
console.log(await echo({ text: ['installed'] }));
""",
    )
    assert completed.stdout.strip() == 'installed'


def test_node_runtime_supports_optional_value_flags(
    tmp_path: Path,
    fixture_ape_path: Path,
):
    output_directory = generate_fixture(tmp_path, fixture_ape_path)
    completed = run_node(
        output_directory,
        """
import { NodeAPEHost } from './src/_host_node.js';
import { APEClient } from './src/_runtime.js';
const operation = {
  result: { format: 'command', option_flag: null },
  levels: [{
    token: null,
    positionals: [],
    options: [{
      api_name: 'label',
      primary_flag: '--label=',
      boolean: false,
      required: false,
      multiple: false,
      value_optional: true,
      runtime_owned: false,
    }],
  }],
};
const client = new APEClient(new NodeAPEHost('unused'), {});
console.log(JSON.stringify({
  absent: client._buildArgv(operation, { label: null }, null),
  flag: client._buildArgv(operation, { label: true }, null),
  value: client._buildArgv(operation, { label: 'value' }, null),
}));
""",
    )
    assert json.loads(completed.stdout) == {
        'absent': [],
        'flag': ['--label='],
        'value': ['--label=value'],
    }


def test_node_backend_generates_typed_event_contract(
    tmp_path: Path,
    fixture_ape_path: Path,
    event_spec,
):
    output_directory = tmp_path / 'generated-node-events'

    NodeGenerator().generate(event_spec, fixture_ape_path, output_directory)
    declarations = (output_directory / 'src' / '_operations.d.ts').read_text(encoding='utf-8')
    operations_source = (output_directory / 'src' / '_operations.js').read_text(encoding='utf-8')

    assert 'export interface ServeProgressEvent' in declarations
    assert 'bytesSent: number;' in declarations
    assert 'speed?: number;' in declarations
    assert 'export interface ServeEventMap' in declarations
    assert 'Promise<ProcessSession<ServeEventMap>>' in declarations
    assert 'events?:' not in declarations
    assert '"runtime_role": "events"' in operations_source


def test_node_runtime_streams_jsonl_events(
    tmp_path: Path,
    fixture_ape_path: Path,
    event_spec,
    event_writer_path: Path,
    event_operation_factory,
):
    output_directory = tmp_path / 'generated-node-events'

    NodeGenerator().generate(event_spec, fixture_ape_path, output_directory)

    operation = event_operation_factory(
        str(event_writer_path),
        bytes_api_name='bytesSent',
    )
    source = f"""
import {{ NodeAPEHost }} from './src/_host_node.js';
import {{ APEClient }} from './src/_runtime.js';

const operation = {json.dumps(operation)};
const client = new APEClient(
  new NodeAPEHost({json.dumps(sys.executable)}),
  {{ transfer: operation }},
);
const received = [];

const session = await client.invoke('transfer');
session.on('progress', (progress) => received.push(progress));

const events = [];

for await (const event of session.events()) {{
  events.push({{
    name: event.name,
    data: event.data,
    known: event.known,
  }});
}}

const returnCode = await session.done;

console.log(JSON.stringify({{
  result: session.result,
  received,
  events,
  returnCode,
}}));
"""

    completed = run_node(output_directory, source)
    values = json.loads(completed.stdout)

    assert values == {
        'result': 'https://example.test/events',
        'received': [
            {'bytesSent': 10, 'speed': 1.5},
            {'bytesSent': 20},
        ],
        'events': [
            {
                'name': 'progress',
                'data': {'bytesSent': 10, 'speed': 1.5},
                'known': True,
            },
            {
                'name': 'progress',
                'data': {'bytesSent': 20},
                'known': True,
            },
            {
                'name': 'future_event',
                'data': {
                    'event': 'future_event',
                    'value': 42,
                },
                'known': False,
            },
        ],
        'returnCode': 0,
    }


def test_node_runtime_rejects_invalid_event_field_types(
    tmp_path: Path,
    fixture_ape_path: Path,
    event_spec,
    invalid_event_writer_path: Path,
    event_operation_factory,
):
    output_directory = tmp_path / 'generated-node-invalid-events'

    NodeGenerator().generate(event_spec, fixture_ape_path, output_directory)

    operation = event_operation_factory(
        str(invalid_event_writer_path),
        bytes_api_name='bytesSent',
    )
    source = f"""
import {{ NodeAPEHost }} from './src/_host_node.js';
import {{ APEClient, APEEventError }} from './src/_runtime.js';

const operation = {json.dumps(operation)};
const client = new APEClient(
  new NodeAPEHost({json.dumps(sys.executable)}),
  {{ transfer: operation }},
);
const session = await client.invoke('transfer');

let message = null;

try {{
  await session.done;
}} catch (error) {{
  if (!(error instanceof APEEventError)) {{
    throw error;
  }}

  message = error.message;
}}

console.log(message);
"""

    completed = run_node(output_directory, source)

    assert 'must be integer' in completed.stdout
