# ปล่อยรุ่นใหม่และย้อนกลับ

บริการนี้รันบนเครื่องของเจ้าของเท่านั้น เพราะอ่านข้อมูลด้วยบัญชีผู้ดูแลของหลายผู้ให้บริการ ภาพรวมอยู่ใน [16-deployment](../diagrams/16-deployment.md)

## ปล่อย

1. CI ของ commit ใน `main` ต้องผ่าน
2. จดรุ่นที่ใช้อยู่ไว้ก่อน: `git rev-parse HEAD`
3. `git pull --ff-only` แล้วเริ่ม `python3 server.py` ใหม่
4. ถ้าไฟล์ใน `ops/systemd/` เปลี่ยน ติดตั้งใหม่ตาม README แล้ว `systemctl --user daemon-reload`

## ย้อนกลับ

1. `git switch --detach <รุ่นที่จดไว้>` แล้วเริ่ม `server.py` ใหม่
2. ถ้าตัวตั้งเวลาเตือนผิด หยุดก่อนได้: `systemctl --user stop cloud-cost-check.timer` และเปิดคืนหลังแก้
3. หลังแก้แล้ว กลับมาที่ `git switch main`

บริการนี้ไม่มีฐานข้อมูล การย้อนโค้ดจึงไม่ย้อนคำสั่งที่ส่งไปผู้ให้บริการแล้ว คำสั่งเหล่านั้นต้องแก้ที่ผู้ให้บริการเอง

## ก่อนถือว่าเสร็จ

`curl http://127.0.0.1:3440/health` ตอบ 200 และ `python3 adapters/cloud_cost_check.py --dry-run` จบโดยไม่มี error (คำสั่งเต็มอยู่ใน README)
