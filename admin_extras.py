'''admin_extras.py - export/import buttons for the admin web page.

Wraps the AdminHandler class from server.py (when its HTTP server is created), so
server.py stays untouched. Needs an authenticated admin session for both routes.
'''
import json
import logging
import socketserver
import time

import alias_backup as ab

log = logging.getLogger('portainer-mcp.admin')


class _Collect:
    def __init__(self):
        self.f = {}

    def tool(self):
        def deco(fn):
            self.f[fn.__name__] = fn
            return fn
        return deco


_collected = _Collect()
ab.register(_collected)
_import = _collected.f['portainer_alias_import']

JS = r'''
(function () {
  var app = document.getElementById('app');
  function run(text, dry) {
    var mode = document.getElementById('xmode').value;
    fetch('/api/import', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ data: text, mode: mode, dry_run: dry }) })
      .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
      .then(function (x) {
        var j = x.j;
        if (!x.ok || j.error) { window.alert('Import fehlgeschlagen: ' + (j.error || 'Fehler')); return; }
        if (dry) {
          var msg = 'Neu: ' + j.added.length + ', überschrieben: ' + j.updated.length +
            ', übersprungen: ' + j.skipped_existing.length + ', entfernt: ' + j.removed.length +
            ', ungültig: ' + Object.keys(j.invalid).length + '\nJetzt importieren?';
          if (window.confirm(msg)) run(text, false);
        } else {
          window.alert('Import abgeschlossen. Aliase gesamt: ' + j.total_after + (j.backup ? '\nSicherung: ' + j.backup : ''));
          load();
        }
      });
  }
  function bar() {
    var add = document.getElementById('add');
    if (!add || document.getElementById('xbar')) return;
    var p = document.createElement('p');
    p.id = 'xbar';
    p.innerHTML = '<button type=button class=ghost id=xexp>Export (JSON)</button> ' +
      '<select id=xmode style="background:#1c242c;color:#e6edf3;border:1px solid #2d3742;border-radius:6px;padding:7px">' +
      '<option value=merge>Nur neue hinzufügen</option><option value=overwrite>Hinzufügen + überschreiben</option>' +
      '<option value=replace>Alles ersetzen</option></select> ' +
      '<button type=button class=ghost id=ximp>Import …</button><input type=file id=xfile accept=".json,application/json" style="display:none">';
    add.parentNode.parentNode.insertBefore(p, add.parentNode.nextSibling);
    document.getElementById('xexp').onclick = function () { window.location = '/api/export'; };
    document.getElementById('ximp').onclick = function () { document.getElementById('xfile').click(); };
    document.getElementById('xfile').onchange = function (ev) {
      var f = ev.target.files[0];
      if (!f) return;
      var rd = new FileReader();
      rd.onload = function () { run(String(rd.result), true); };
      rd.readAsText(f);
      ev.target.value = '';
    };
  }
  new MutationObserver(bar).observe(app, { childList: true });
  bar();
})();
'''
INJECT = ('<script>' + JS + '</script>').encode('utf-8')


def _extend(base):
    class ExtendedAdminHandler(base):
        def _send(self, status, body, ctype, extra=None):
            if ctype.startswith('text/html') and b'</body>' in body:
                body = body.replace(b'</body>', INJECT + b'</body>', 1)
            super()._send(status, body, ctype, extra)

        def do_GET(self):  # noqa: N802
            if self.path.split('?', 1)[0] == '/api/export':
                if not self._authed():
                    self._json(401, {'error': 'unauthorized'})
                    return
                payload = {'version': 1, 'exported_at': time.strftime('%Y-%m-%dT%H:%M:%S%z'),
                           'aliases': ab._read_current()}
                name = time.strftime('portainer_aliases-%Y%m%d-%H%M%S.json')
                log.info('aliases exported via admin page')
                self._send(200, json.dumps(payload, indent=2, ensure_ascii=False).encode('utf-8'),
                           'application/json', {'Content-Disposition': f'attachment; filename="{name}"'})
                return
            super().do_GET()

        def do_POST(self):  # noqa: N802
            if self.path.split('?', 1)[0] == '/api/import':
                if not self._authed():
                    self._json(401, {'error': 'unauthorized'})
                    return
                try:
                    body = json.loads(self._body())
                    result = _import(data=str(body.get('data') or ''), mode=str(body.get('mode') or 'merge'),
                                     dry_run=bool(body.get('dry_run')))
                except Exception:  # noqa: BLE001
                    self._json(400, {'error': 'invalid request'})
                    return
                self._json(400 if 'error' in result else 200, result)
                return
            super().do_POST()

    return ExtendedAdminHandler


def install() -> None:
    '''Wrap AdminHandler as soon as server.py creates its HTTP server.'''
    orig = socketserver.TCPServer.__init__

    def patched(self, server_address, RequestHandlerClass, *args, **kwargs):
        if getattr(RequestHandlerClass, '__name__', '') == 'AdminHandler' and hasattr(RequestHandlerClass, '_authed'):
            try:
                RequestHandlerClass = _extend(RequestHandlerClass)
                log.info('admin page: export/import enabled')
            except Exception:  # noqa: BLE001 - never break the base server
                log.exception('could not extend admin page')
        orig(self, server_address, RequestHandlerClass, *args, **kwargs)

    socketserver.TCPServer.__init__ = patched
