'''Entry point: registers the extra tools, then runs server.py unchanged.'''
import importlib
import logging
import os
import runpy
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

for _mod in ('tools_ops', 'alias_backup', 'admin_extras'):
    try:
        importlib.import_module(_mod).install()
    except Exception:  # noqa: BLE001 - the base server must start regardless
        logging.getLogger('portainer-mcp').exception('extra module %s disabled', _mod)

runpy.run_path(os.path.join(HERE, 'server.py'), run_name='__main__')
