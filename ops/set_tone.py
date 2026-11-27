#!/usr/bin/env python3
"""set_tone.py — 给 stories.style_json 写/清 tone（全书文风契约, 覆盖 gen_story DEFAULT_TONE）

用法:
  python3 ops/set_tone.py <story_id> <tone_file>   # 注入/更新 tone
  python3 ops/set_tone.py <story_id> --clear       # 清除 tone（回落 DEFAULT_TONE）
  python3 ops/set_tone.py <story_id> --show        # 查看当前 tone
"""
import json, sqlite3, sys, os

DB = os.path.join(os.path.dirname(__file__), '..', 'server', 'homestead.db')

def main():
    if len(sys.argv) < 3:
        print(__doc__); return 1
    sid, arg = int(sys.argv[1]), sys.argv[2]
    con = sqlite3.connect(DB)
    cur = con.cursor()
    row = cur.execute('SELECT title, style_json FROM stories WHERE id=?', (sid,)).fetchone()
    if not row:
        print(f'[fail] story {sid} 不存在'); return 1
    title, raw = row
    style = json.loads(raw) if raw else {}
    if arg == '--show':
        tone = style.get('tone') or '(空, 走 DEFAULT_TONE)'
        print(f'#{sid}《{title}》 tone[{len(tone)}字]:\n{tone}')
        return 0
    if arg == '--clear':
        style.pop('tone', None)
        cur.execute('UPDATE stories SET style_json=? WHERE id=?', (json.dumps(style, ensure_ascii=False), sid))
        con.commit(); print(f'#{sid}《{title}》 tone 已清除'); return 0
    if not os.path.exists(arg):
        print(f'[fail] 文件不存在: {arg}'); return 1
    tone = open(arg, encoding='utf-8').read().strip()
    style['tone'] = tone
    cur.execute('UPDATE stories SET style_json=? WHERE id=?', (json.dumps(style, ensure_ascii=False), sid))
    con.commit()
    print(f'#{sid}《{title}》 tone 已注入 [{len(tone)}字] (原style键: {list(style.keys())})')
    return 0

if __name__ == '__main__':
    sys.exit(main())
