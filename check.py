# Проверка правил и отчёта: BOT_TOKEN=x DB_PATH=/tmp/check.db python check.py
import sys; import os; sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from datetime import datetime, timedelta
import bot
P = bot.parse_rules
cases = {
 'план 75': ('plan', 75), 'План на январь 150 заказов': ('plan', 150), 'план: 40': ('plan', 40),
 'планирую 3 встречи': None, 'планы на завтра 2 встречи': None,
 'продала': ('sale', 1, None), 'продано 3': ('sale', 3, None), '#78 продала платье': ('sale', 1, 78),
 'продала 500 сомони': ('sale', 1, None), 'продала платье за 300': ('sale', 1, None),
 'продала 2 платья': ('sale', 2, None), 'не продала': None, 'возврат': None, 'привет': None,
 '➕ Продажа': ('sale', 1, None),
 'Доставить до 17:00\n\nШапка\n\nАдрес в сторону славянского\n\nНомер телефона 113030288\n\nОбщая сумма 80 сомон \n\n#49': ('sale', 1, 49),
 'Платье синее\nСумма 250 сомони\n#50': ('sale', 1, 50),
 'кто взял #49?': None,
}
bad = [(t, P(t), e) for t, e in cases.items() if P(t) != e]
for b in bad: print('FAIL', b)

# переход месяца: ноябрь и декабрь не смешиваются
TZ = bot.TZ; C = 777
db = bot.db
def add(uid, name, qty, dt): db.execute("INSERT INTO sales VALUES (?,?,?,?,?,?,?)", (C, uid, name, qty, None, dt.isoformat(), None))
dec1 = datetime(2026, 12, 1, tzinfo=TZ); nov1 = datetime(2026, 11, 1, tzinfo=TZ)
add(1, 'Нуш', 5, datetime(2026, 11, 30, 23, 0, tzinfo=TZ))
add(2, 'Мадина', 7, datetime(2026, 11, 15, 12, 0, tzinfo=TZ))
add(1, 'Нуш', 2, datetime(2026, 12, 1, 0, 30, tzinfo=TZ))
db.execute("INSERT INTO plans VALUES (?,?,?,?,?)", (C, 1, 'Нуш', '2026-11', 10))
db.execute("INSERT INTO plans VALUES (?,?,?,?,?)", (C, 2, 'Мадина', '2026-11', 5))
nov = bot.build_report(C, nov1)
dec = bot.build_report(C, dec1)
checks = [('Ноябрь' in nov, 'nov title'), ('Общая - 12 заказов' in nov, 'nov total 12'),
          ('План на Ноябрь 15' in nov, 'nov plan 15'), ('осталось 3' in nov, 'nov remaining 3'),
          ('Общая - 2 заказов' in dec, 'dec total 2 (no Nov leak)')]
for ok, name in checks:
    if not ok: print('FAIL', name)
total = len(cases) + len(checks); failed = len(bad) + sum(not ok for ok, _ in checks)
print(f'passed={total-failed} failed={failed} total={total}')
print('---'); print(nov)
sys.exit(1 if failed else 0)
