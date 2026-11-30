import json

try:
    r = json.load(open('/tmp/remote_state.json'))
    l = json.load(open('gold_state.json'))
    if str(r.get('last_run', '')) > str(l.get('last_run', '')):
        json.dump(r, open('gold_state.json', 'w'), ensure_ascii=False)
        print('use remote state', r.get('last_run'))
    else:
        print('keep cache state', l.get('last_run'))
except Exception as e:
    print('merge skip:', e)
