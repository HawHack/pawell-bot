import tempfile
import unittest
from pathlib import Path
import bot, control, max_relay
from unittest.mock import Mock, patch


class Controls(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/"test.db"
        bot.initialize(self.path)

    def send(self, cmd, mid, actor=1, chat=-12):
        msg = dict(sender=dict(user_id=actor,is_bot=False), recipient=dict(chat_id=chat,chat_type="chat"),
                   timestamp=int(control.time.time()*1000), body=dict(mid=mid,text=cmd))
        max_relay.store_events(self.path,-12,[dict(update_type="message_created",message=msg)])

    def test_status_button(self):
        with bot.database(self.path) as db:
            db.execute("insert into cases(peer,reason) values(3,'test')")
            db.execute("insert into max_cards values(-12,'card',3,1)")
        event=dict(update_type="message_callback", callback=dict(callback_id="abc",payload="bot:status",
                   user=dict(is_bot=False,user_id=21)),message=dict(recipient=dict(chat_id=-12,chat_type="chat"),body=dict(mid="card")))
        max_relay.store_events(self.path,-12,[event,event])
        with bot.database(self.path) as db:
            rows=db.execute("select channel,body from outbox").fetchall()
            self.assertEqual(len(rows),1)
            self.assertEqual(rows[0][0],"max")
            self.assertIn("PAWELL",rows[0][1])

    def test_pause(self):
        kb = bot.read_kb()
        bot.accept(self.path,kb,1,1,"Как заказать фото?",10)
        self.send("/pause","a")
        bot.initialize(self.path)
        bot.accept(self.path,kb,2,2,"Помогите пожалуйста",10)
        with bot.database(self.path) as db:
            self.assertTrue(control.paused(db))
            self.assertEqual(db.execute("select count(*) from cases").fetchone()[0],0)
            self.assertEqual(db.execute("select state from outbox where event=1").fetchone()[0],"cancelled")
            db.execute("insert into cases(peer,reason) values(3,'test')")
            db.execute("insert into max_cards values(-12,'card',3,1)")
            bot.enqueue(db,3,3,"max","test",True,1)
        bot.accept(self.path,kb,4,3,"Дополнение",10)
        self.send("/resume","b")
        self.send("/pause","a")
        self.send("/status","c")
        self.assertFalse(bot.reply_to_edit(self.path,kb,2,2,"Как заказать фото?"))
        bot.accept(self.path,kb,2,2,"Помогите пожалуйста",10)
        bot.accept(self.path,kb,5,2,"Как заказать фото?",10)
        with bot.database(self.path) as db:
            self.assertFalse(control.paused(db))
            self.assertEqual(db.execute("select event from outbox where channel='vk' and state='pending'").fetchall()[0][0],5)
            self.assertEqual(db.execute("select case_id from outbox where event=4").fetchone()[0],1)
            self.assertFalse(db.execute("select 1 from outbox where event=2").fetchone())

    @patch.object(control,"admins",{2})
    def test_permissions(self):
        self.send("/pause","a",1)
        self.send("/pause","b",2,-13)
        with bot.database(self.path) as db:
            self.assertFalse(control.paused(db))
        self.send("/pause","c",2)
        with bot.database(self.path) as db:
            self.assertTrue(control.paused(db))

    def test_monitor(self):
        stop, delivery = Mock(), Mock()
        stop.is_set.side_effect=[False,False,False,True]
        with patch.object(control,"started",0),patch.object(control.time,"monotonic",return_value=200),patch.object(control,"problems",side_effect=[["ВК"],["ВК"],[]]):
            control.monitor(delivery,stop,"",Mock())
        self.assertEqual(delivery.send.call_count,2)
