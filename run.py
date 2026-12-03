'''Entry point: registers the extra tools, then runs server.py unchanged.'''
import logging
import os
import runpy
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

try:
    import tools_ops
    tools_ops.install()
except Exception:  # noqa: BLE001 - the base server must start regardless
    logging.getLogger('portainer-mcp').exception('extra tools disabled')

runpy.run_path(os.path.join(HERE, 'server.py'), run_name='__main__')
