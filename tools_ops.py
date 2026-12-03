'''tools_ops.py - additional operations tools for hAI.PortainerMCP.

Self-contained (reads the alias file itself). run.py calls install(), which adds
these tools to the FastMCP instance created in server.py, so server.py stays untouched.
'''
import concurrent.futures
import json
import logging
import os
import re
import ssl
import urllib.error
import urllib.request

log = logging.getLogger('portainer-mcp.ops')

ALIASES_FILE = os.getenv('PORTAINER_ALIASES_FILE', 'data/portainer_aliases.json')
REF_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$')
STACK_RE = re.compile(r'^[a-z0-9][a-z0-9_-]{0,62}$')
EXIT_RE = re.compile(r'Exited \((-?\d+)\)')


def allow_insecure_tls() -> None:
    '''PORTAINER_INSECURE_TLS=true accepts self-signed Portainer certificates (process-wide).'''
    if os.getenv('PORTAINER_INSECURE_TLS', '').strip().lower() in ('1', 'true', 'yes'):
        ssl._create_default_https_context = ssl._create_unverified_context
        log.warning('PORTAINER_INSECURE_TLS is on: TLS certificates are NOT verified')


def _load(alias):
    try:
        with open(ALIASES_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    a = data.get(alias) if isinstance(data, dict) else None
    if not isinstance(a, dict) or not a.get('url') or not a.get('api_key'):
        return None, {'error': f'alias {alias!r} not found'}
    return a, None


def _failed(status):
    return status == 0 or status >= 400


def _call(a, path, method='GET', payload=None, raw=False, timeout=30):
    data = None
    headers = {'X-API-Key': a['api_key']}
    if payload is not None:
        data = json.dumps(payload).encode('utf-8')
        headers['Content-Type'] = 'application/json'
    req = urllib.request.Request(a['url'].rstrip('/') + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            body = res.read()
            status = res.status
    except urllib.error.HTTPError as e:
        if e.code == 304:
            return 304, {}
        return e.code, {'error': e.reason, 'detail': e.read()[:2000].decode('utf-8', 'replace')}
    except Exception as e:  # noqa: BLE001 - surfaced to the agent
        return 0, {'error': str(e)}
    if raw:
        return status, body
    if not body:
        return status, {}
    try:
        return status, json.loads(body)
    except ValueError:
        return status, {'raw': body.decode('utf-8', 'replace')[:2000]}


def _ctx(alias, endpoint_id):
    a, err = _load(alias)
    if err:
        return None, None, err
    if endpoint_id is not None:
        return a, endpoint_id, None
    status, eps = _call(a, '/api/endpoints')
    if not isinstance(eps, list):
        return None, None, {'alias': alias, 'status': status, 'error': eps}
    if not eps:
        return None, None, {'alias': alias, 'error': 'no endpoints found'}
    return a, eps[0].get('Id'), None


def _containers(a, ep, all_=True):
    status, body = _call(a, f'/api/endpoints/{ep}/docker/containers/json?all={str(all_).lower()}')
    if _failed(status) or not isinstance(body, list):
        return None, {'status': status, 'error': body}
    return body, None


def _name(c):
    return (c.get('Names') or [''])[0].lstrip('/')


def _brief(c):
    return {'name': _name(c), 'id': (c.get('Id') or '')[:12], 'image': c.get('Image'),
            'state': c.get('State'), 'status': c.get('Status'),
            'stack': (c.get('Labels') or {}).get('com.docker.compose.project')}


def _classify(c):
    state = (c.get('State') or '').lower()
    status = c.get('Status') or ''
    if 'unhealthy' in status:
        return 'problem', 'unhealthy'
    if state == 'restarting':
        return 'problem', 'restarting (crash loop)'
    if state == 'dead':
        return 'problem', 'dead'
    if state == 'exited':
        m = EXIT_RE.search(status)
        code = int(m.group(1)) if m else None
        if code not in (0, None):
            return 'problem', f'exited with code {code}'
        return 'stopped', 'exited cleanly' if code == 0 else 'exited'
    if state == 'created':
        return 'stopped', 'created, never started'
    if state == 'paused':
        return 'stopped', 'paused'
    return None


def _ports(c):
    pub, internal = {}, set()
    for p in c.get('Ports') or []:
        priv = f"{p.get('PrivatePort')}/{p.get('Type', 'tcp')}"
        if p.get('PublicPort'):
            key = (p['PublicPort'], priv)
            if key not in pub or pub[key] == '::':
                pub[key] = p.get('IP') or '0.0.0.0'
        else:
            internal.add(priv)
    published = [f'{ip}:{pp}->{priv}' for (pp, priv), ip in sorted(pub.items())]
    return published, sorted(internal - {priv for (_, priv) in pub})


def _demux(raw):
    if len(raw) >= 8 and raw[0] in (0, 1, 2) and raw[1:4] == b'\x00\x00\x00':
        out, i = [], 0
        while i + 8 <= len(raw):
            size = int.from_bytes(raw[i + 4:i + 8], 'big')
            out.append(raw[i + 8:i + 8 + size])
            i += 8 + size
        raw = b''.join(out)
    return raw.decode('utf-8', 'replace')


def _ref_ok(ref):
    return isinstance(ref, str) and bool(REF_RE.match(ref))


def register(mcp):
    @mcp.tool()
    def portainer_overview(alias: str) -> dict:
        '''Quick health overview of one Portainer instance: per endpoint the number of running containers plus problem and stopped containers.'''
        a, err = _load(alias)
        if err:
            return err
        status, eps = _call(a, '/api/endpoints')
        if not isinstance(eps, list):
            return {'alias': alias, 'status': status, 'error': eps}
        rows = []
        for e in eps:
            row = {'endpoint_id': e.get('Id'), 'name': e.get('Name'), 'up': e.get('Status') == 1}
            if row['up']:
                cs, cerr = _containers(a, e.get('Id'))
                if cs is None:
                    row['error'] = cerr
                else:
                    kinds = [(c, _classify(c)) for c in cs]
                    row['containers'] = len(cs)
                    row['running'] = sum(1 for c in cs if c.get('State') == 'running')
                    row['problems'] = [f'{_name(c)}: {k[1]}' for c, k in kinds if k and k[0] == 'problem']
                    row['stopped'] = [_name(c) for c, k in kinds if k and k[0] == 'stopped']
            rows.append(row)
        return {'alias': alias, 'endpoints': rows}

    @mcp.tool()
    def portainer_containers_problems(alias: str, endpoint_id: int | None = None) -> dict:
        '''Find containers that are not healthy: problems (unhealthy, restarting, crashed with exit code != 0, dead) and stopped ones (exited cleanly, created, paused).'''
        a, ep, err = _ctx(alias, endpoint_id)
        if err:
            return err
        cs, cerr = _containers(a, ep)
        if cs is None:
            return {'alias': alias, 'endpoint_id': ep, **cerr}
        problems, stopped = [], []
        for c in cs:
            k = _classify(c)
            if k:
                (problems if k[0] == 'problem' else stopped).append({**_brief(c), 'reason': k[1]})
        return {'alias': alias, 'endpoint_id': ep, 'total': len(cs), 'problems': problems, 'stopped': stopped}

    @mcp.tool()
    def portainer_ports(alias: str, endpoint_id: int | None = None, all: bool = False) -> dict:
        '''Show published (host->container) and internal-only ports per container. Containers on host network show no ports here.'''
        a, ep, err = _ctx(alias, endpoint_id)
        if err:
            return err
        cs, cerr = _containers(a, ep, all)
        if cs is None:
            return {'alias': alias, 'endpoint_id': ep, **cerr}
        rows = []
        for c in cs:
            pub, internal = _ports(c)
            mode = (c.get('HostConfig') or {}).get('NetworkMode')
            rows.append({'name': _name(c), 'state': c.get('State'), 'published': pub,
                         'internal_only': internal, 'network_mode': mode})
        return {'alias': alias, 'endpoint_id': ep, 'containers': rows}

    @mcp.tool()
    def portainer_container_inspect(alias: str, container: str, endpoint_id: int | None = None) -> dict:
        '''Details of one container (name or id): state, health, exit code, restart count, ports, mounts, networks, env variable NAMES (values are hidden).'''
        if not _ref_ok(container):
            return {'error': 'invalid container name/id'}
        a, ep, err = _ctx(alias, endpoint_id)
        if err:
            return err
        status, d = _call(a, f'/api/endpoints/{ep}/docker/containers/{container}/json')
        if _failed(status) or not isinstance(d, dict):
            return {'alias': alias, 'endpoint_id': ep, 'status': status, 'error': d}
        st, cfg, hc = d.get('State') or {}, d.get('Config') or {}, d.get('HostConfig') or {}
        net = d.get('NetworkSettings') or {}
        return {
            'alias': alias, 'endpoint_id': ep,
            'name': (d.get('Name') or '').lstrip('/'), 'id': (d.get('Id') or '')[:12],
            'image': cfg.get('Image'), 'state': st.get('Status'), 'running': st.get('Running'),
            'exit_code': st.get('ExitCode'), 'error': st.get('Error') or None, 'oom_killed': st.get('OOMKilled'),
            'started_at': st.get('StartedAt'), 'finished_at': st.get('FinishedAt'),
            'restart_count': d.get('RestartCount'),
            'health': (st.get('Health') or {}).get('Status'),
            'restart_policy': (hc.get('RestartPolicy') or {}).get('Name'),
            'network_mode': hc.get('NetworkMode'),
            'ports': net.get('Ports'),
            'networks': {n: v.get('IPAddress') for n, v in (net.get('Networks') or {}).items()},
            'mounts': [{'type': m.get('Type'), 'source': m.get('Source'), 'target': m.get('Destination'),
                        'rw': m.get('RW')} for m in d.get('Mounts') or []],
            'env_names': sorted(e.split('=', 1)[0] for e in cfg.get('Env') or []),
            'command': cfg.get('Cmd'),
            'stack': (cfg.get('Labels') or {}).get('com.docker.compose.project'),
        }

    @mcp.tool()
    def portainer_container_logs(alias: str, container: str, tail: int = 100, endpoint_id: int | None = None) -> dict:
        '''Last log lines (default 100, max 500) of a container (name or id), stdout and stderr with timestamps.'''
        if not _ref_ok(container):
            return {'error': 'invalid container name/id'}
        a, ep, err = _ctx(alias, endpoint_id)
        if err:
            return err
        n = max(1, min(int(tail), 500))
        status, raw = _call(a, f'/api/endpoints/{ep}/docker/containers/{container}/logs?stdout=1&stderr=1&timestamps=1&tail={n}', raw=True)
        if _failed(status) or not isinstance(raw, bytes):
            return {'alias': alias, 'endpoint_id': ep, 'status': status, 'error': raw}
        text = _demux(raw)
        return {'alias': alias, 'endpoint_id': ep, 'container': container, 'logs': text[-20000:]}

    @mcp.tool()
    def portainer_image_updates(alias: str, endpoint_id: int | None = None, include_stopped: bool = False, limit: int = 40) -> dict:
        '''Check which containers run an outdated image (uses Portainer's image status check against the registry). Status values: updated, outdated, skipped, error. May take a while.'''
        a, ep, err = _ctx(alias, endpoint_id)
        if err:
            return err
        cs, cerr = _containers(a, ep, include_stopped)
        if cs is None:
            return {'alias': alias, 'endpoint_id': ep, **cerr}
        cs = cs[:max(1, min(int(limit), 100))]

        def check(c):
            st, body = _call(a, f"/api/docker/{ep}/containers/{c.get('Id')}/image_status", timeout=60)
            ok = not _failed(st) and isinstance(body, dict)
            return c, (str(body.get('Status')) if ok else f'error ({st})')

        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex:
            results = list(ex.map(check, cs))
        outdated = [_brief(c) for c, s in results if s == 'outdated']
        other = [{**_brief(c), 'image_status': s} for c, s in results if s not in ('updated', 'outdated')]
        return {'alias': alias, 'endpoint_id': ep, 'checked': len(results),
                'up_to_date': sum(1 for _, s in results if s == 'updated'),
                'outdated': outdated, 'unknown_or_skipped': other,
                'hint': 'Update stack containers with portainer_stack_redeploy(pull_image=true).'}

    @mcp.tool()
    def portainer_container_action(alias: str, container: str, action: str, endpoint_id: int | None = None) -> dict:
        '''Start, stop or restart one container (name or id). action = start | stop | restart.'''
        if action not in ('start', 'stop', 'restart'):
            return {'error': 'action must be start, stop or restart'}
        if not _ref_ok(container):
            return {'error': 'invalid container name/id'}
        a, ep, err = _ctx(alias, endpoint_id)
        if err:
            return err
        path = f'/api/endpoints/{ep}/docker/containers/{container}/{action}'
        if action != 'start':
            path += '?t=10'
        status, body = _call(a, path, 'POST', timeout=60)
        if status == 304:
            return {'alias': alias, 'ok': True, 'note': f'container already in state for {action}'}
        if _failed(status):
            return {'alias': alias, 'ok': False, 'status': status, 'error': body}
        log.info('container %s: %s on %s (endpoint %s)', container, action, alias, ep)
        return {'alias': alias, 'endpoint_id': ep, 'ok': True, 'container': container, 'action': action}

    @mcp.tool()
    def portainer_stack_get(alias: str, stack_id: int, include_file: bool = False) -> dict:
        '''Details of one stack (type, status, endpoint, Git source, env variable names). include_file=true also returns the compose file.'''
        a, err = _load(alias)
        if err:
            return err
        status, s = _call(a, f'/api/stacks/{int(stack_id)}')
        if _failed(status) or not isinstance(s, dict):
            return {'alias': alias, 'status': status, 'error': s}
        git = s.get('GitConfig') or {}
        out = {'alias': alias, 'id': s.get('Id'), 'name': s.get('Name'), 'type': s.get('Type'),
               'status': s.get('Status'), 'endpoint_id': s.get('EndpointId'),
               'git': {'url': git.get('URL'), 'ref': git.get('ReferenceName')} if git else None,
               'env_names': [e.get('name') for e in s.get('Env') or []]}
        if include_file:
            fs, fb = _call(a, f'/api/stacks/{int(stack_id)}/file')
            out['file'] = fb.get('StackFileContent') if isinstance(fb, dict) and not _failed(fs) else {'error': fb}
        return out

    @mcp.tool()
    def portainer_stack_action(alias: str, stack_id: int, action: str) -> dict:
        '''Start or stop a whole stack. action = start | stop.'''
        if action not in ('start', 'stop'):
            return {'error': 'action must be start or stop'}
        a, err = _load(alias)
        if err:
            return err
        status, s = _call(a, f'/api/stacks/{int(stack_id)}')
        if _failed(status) or not isinstance(s, dict):
            return {'alias': alias, 'status': status, 'error': s}
        status, body = _call(a, f"/api/stacks/{int(stack_id)}/{action}?endpointId={s.get('EndpointId')}", 'POST', timeout=120)
        if _failed(status):
            return {'alias': alias, 'ok': False, 'status': status, 'error': body}
        log.info('stack %s: %s on %s', stack_id, action, alias)
        return {'alias': alias, 'ok': True, 'stack': s.get('Name'), 'action': action}

    @mcp.tool()
    def portainer_stack_redeploy(alias: str, stack_id: int, pull_image: bool = True) -> dict:
        '''Redeploy a standalone compose stack, by default re-pulling its images (= update). Works for file-based and Git-based stacks (Git stacks with private repos may need credentials stored in Portainer).'''
        a, err = _load(alias)
        if err:
            return err
        sid = int(stack_id)
        status, s = _call(a, f'/api/stacks/{sid}')
        if _failed(status) or not isinstance(s, dict):
            return {'alias': alias, 'status': status, 'error': s}
        if s.get('Type') != 2:
            return {'error': 'only standalone docker compose stacks (type 2) are supported'}
        ep, env = s.get('EndpointId'), s.get('Env') or []
        git = s.get('GitConfig')
        if git:
            payload = {'RepositoryReferenceName': git.get('ReferenceName') or '', 'Prune': False,
                       'PullImage': pull_image, 'RepullImageAndRedeploy': pull_image, 'Env': env}
            status, body = _call(a, f'/api/stacks/{sid}/git/redeploy?endpointId={ep}', 'PUT', payload, timeout=300)
        else:
            fs, fb = _call(a, f'/api/stacks/{sid}/file')
            content = fb.get('StackFileContent') if isinstance(fb, dict) and not _failed(fs) else None
            if not content:
                return {'alias': alias, 'ok': False, 'error': 'could not read stack file', 'detail': fb}
            payload = {'stackFileContent': content, 'env': env, 'prune': False,
                       'pullImage': pull_image, 'RepullImageAndRedeploy': pull_image}
            status, body = _call(a, f'/api/stacks/{sid}?endpointId={ep}', 'PUT', payload, timeout=300)
        if _failed(status):
            return {'alias': alias, 'ok': False, 'status': status, 'error': body}
        log.info('stack %s redeployed on %s (pull_image=%s)', s.get('Name'), alias, pull_image)
        return {'alias': alias, 'ok': True, 'stack': s.get('Name'), 'pull_image': pull_image}

    @mcp.tool()
    def portainer_stack_create(alias: str, stack_name: str, compose: str, env: dict[str, str] | None = None,
                               endpoint_id: int | None = None) -> dict:
        '''Create and start a new standalone compose stack from compose file content, with optional environment variables (env = {NAME: value}).'''
        if not STACK_RE.match(stack_name):
            return {'error': 'invalid stack_name (a-z0-9, _, -, max 63 chars)'}
        if 'services' not in compose:
            return {'error': 'compose content must contain a services: section'}
        a, ep, err = _ctx(alias, endpoint_id)
        if err:
            return err
        payload = {'name': stack_name, 'stackFileContent': compose,
                   'env': [{'name': k, 'value': str(v)} for k, v in (env or {}).items()]}
        status, body = _call(a, f'/api/stacks/create/standalone/string?endpointId={ep}', 'POST', payload, timeout=300)
        if _failed(status):
            return {'alias': alias, 'ok': False, 'status': status, 'error': body}
        log.info('stack %s created on %s (endpoint %s)', stack_name, alias, ep)
        return {'alias': alias, 'ok': True, 'endpoint_id': ep, 'stack_id': body.get('Id') if isinstance(body, dict) else None}


def install() -> None:
    '''Patch FastMCP so every instance created afterwards also gets the tools above.'''
    allow_insecure_tls()
    from mcp.server.fastmcp import FastMCP
    orig = FastMCP.__init__

    def patched(self, *args, **kwargs):
        orig(self, *args, **kwargs)
        if not getattr(self, '_ops_tools', False):
            self._ops_tools = True
            try:
                register(self)
                log.info('extra operations tools registered')
            except Exception:  # noqa: BLE001 - never break the base server
                log.exception('could not register extra operations tools')

    FastMCP.__init__ = patched
