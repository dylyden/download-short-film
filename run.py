import sys
import os

_cur = os.path.dirname(os.path.abspath(__file__))
app_zip = os.path.join(_cur, 'app.zip')
if app_zip not in sys.path:
    sys.path.append(app_zip)

if _cur in sys.path:
    sys.path.remove(_cur)
sys.path.insert(0, _cur)

import uvicorn
import server

if __name__ == '__main__':
    uvicorn.run(server.app, host='127.0.0.1', port=8000, reload=False, workers=1)
