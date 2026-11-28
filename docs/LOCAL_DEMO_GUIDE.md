# Panduan Demo Lokal SITARA

Panduan ini menyiapkan demo di komputer lokal. Gunakan hanya data sintetis; jangan memasukkan notulen, daftar peserta, kredensial, atau dokumen rapat yang nyata.

## Kondisi lokal saat panduan disiapkan

- Frontend tersedia di `http://127.0.0.1:5173/`.
- API lokal merespons `http://127.0.0.1:8000/api/v1/health`.
- Database yang dipakai saat panduan ini diverifikasi adalah `sitara_dev`, dengan migrasi `0026_notification_email_delivery`; ini adalah snapshot saat panduan dibuat, bukan status migrasi terbaru.
- Source saat ini memerlukan migration head `0033_break_glass_recovery`, termasuk migrasi `0027` sampai `0033`. Terapkan ke database lokal setelah memastikan targetnya `sitara_dev` sebelum mencoba fitur PIC pendukung di notulensi.
- Sudah ada dua rapat sintetis:
  - `DEMO-RAPIM-2026-11-01` — Monitoring Program Prioritas Semester Genap.
  - `DEMO-RAPIM-2026-11-02` — Koordinasi Kemitraan dan Komunikasi Internal.
- Saat pengecekan, email notifikasi aktif dan worker email berjalan. Karena itu gunakan alur baca-saja selama demo.

Status di atas menggambarkan komputer lokal saat panduan ini disiapkan dan dapat berubah.

## Menjalankan aplikasi

Jika layanan belum berjalan, dari PowerShell di root repository:

```powershell
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d
```

Gunakan override development ini jika Vite berjalan di host dan API berjalan
di Docker. Tanpanya, API hanya berada pada jaringan internal dan host tidak
dapat mengaksesnya. Port API dan proxy PostgreSQL dibatasi ke `127.0.0.1`;
jangan gunakan override ini di production.

Jika frontend belum berjalan:

```powershell
Set-Location frontend
npm run dev -- --host 127.0.0.1
```

Proxy API bawaan mengarah ke `http://127.0.0.1:8000`. Untuk API lokal terisolasi
di port lain, atur target sebelum menjalankan Vite, misalnya:

```powershell
$env:VITE_API_PROXY_TARGET = "http://127.0.0.1:8001"
npm.cmd run dev -- --host 127.0.0.1 --port 5174
```

Buka `http://127.0.0.1:5173/`. Pastikan API sehat dengan:

```powershell
Invoke-WebRequest -Uri "http://127.0.0.1:8000/api/v1/health" -UseBasicParsing
```

Jangan mengaktifkan profile `notification-email` untuk demo. Worker email sudah berjalan pada kondisi lokal yang diperiksa.

## Menerapkan pembaruan fitur lokal

Perubahan source di folder repository tidak otomatis memperbarui image API Docker. Untuk memakai fitur terbaru, pastikan dahulu konfigurasi Compose mengarah ke database lokal `sitara_dev`, lalu dari root repository jalankan:

```powershell
docker compose -f docker-compose.yml -f docker-compose.dev.yml build api
docker compose -f docker-compose.yml -f docker-compose.dev.yml run --rm api alembic upgrade head
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d api
```

Ini menerapkan migrasi skema terbaru; jangan jalankan pada database production atau database bersama. Jika Vite sedang berjalan dari folder `frontend` repository ini, refresh browser setelah API sehat. Jika tidak, mulai ulang Vite dengan perintah di atas.

## Alur presentasi yang disarankan

1. Masuk memakai akun lokal sintetis yang sudah tersedia. Gunakan akun **Rektor** bila tersedia agar presentasi tetap baca-saja.
2. Tunjukkan Dashboard, lalu buka salah satu rapat `DEMO-RAPIM` untuk melihat agenda dan notulensi.
3. Tunjukkan Decision Brief dari rapat yang sama.
4. Buka Repository untuk memperlihatkan arsip rapat dan dokumen terkait.
5. Buka Tindak Lanjut untuk memperlihatkan daftar tugas, tenggat, dan status; buka detail tanpa mengubah data.

Email notifikasi saat ini aktif. Jangan membuat atau mengedit tugas, mengubah status, atau mengirim/meninjau Decision Brief selama demo ini; tindakan tersebut dapat menghasilkan notifikasi atau email. Jika demo harus mencakup alur perubahan data, matikan email pada API dan worker terlebih dahulu dengan persetujuan operator lokal.

## Kredensial dan data

- Gunakan hanya kredensial lokal yang sudah disimpan secara privat. Jangan menaruh password di repository, panduan, screenshot, atau pesan.
- Jangan menyalin `.env` atau kredensial ke GitHub.
- Jangan jalankan seed ulang: rapat sintetis demo sudah tersedia. Seed `backend.app.seed_demo_rapims` hanya ditujukan untuk database PostgreSQL lokal berakhiran `_dev` atau `_development`, tetapi membuat data baru dan tidak diperlukan untuk demo saat ini.
- Jangan gunakan data demo ini sebagai data resmi atau production.
- Jangan jalankan `docker compose down -v`; opsi tersebut menghapus volume database dan file lokal.

## Batasan

Demo ini berjalan hanya di komputer lokal dan tidak dapat diakses atasan dari internet. Ini bukan deployment production; kesiapan migrasi production, backup/restore, dan deployment belum diverifikasi.

## Pemulihan Super Admin (break-glass)

CLI ini hanya untuk pemulihan satu akun Super Admin aktif yang sudah ada pada
database disposable Stage 4.4. Ini bukan endpoint HTTP, bukan seed, dan tidak
membuat akun atau mengubah role. CLI menolak selain `APP_ENV=testing` dan
memverifikasi fingerprint dari koneksi database aktual melalui session factory
aplikasi:

- Database `sitara-stage44-e7761be7_test`, role `sitara_stage44`.
- Server `192.168.128.2:5432`, PostgreSQL `16.15`.
- PostgreSQL system identifier `7712941118774767650`.

Jalankan hanya setelah mendapat otorisasi operator yang sesuai, dari terminal
lokal interaktif. Pada setup container, gunakan hanya container API Stage 4.4
yang sudah berjalan dan telah memuat versi kode yang ditinjau; jangan
menjalankan `compose up/run` atau membangun ulang environment untuk membuat
target baru. Contoh untuk container yang telah diverifikasi:

```powershell
docker exec -it sitara-stage44-e7761be7-api-1 python -m app.break_glass_recovery
```

Jika CLI belum tersedia di image API yang disetujui, berhenti dan minta
persetujuan terpisah untuk memperbarui image; jangan menjalankan migration atau
menyalakan container sebagai jalan pintas.

Otorisasi operator tidak diverifikasi oleh CLI; aktor event aplikasi tetap
`SYSTEM` dan bukan identitas manusia yang menjalankannya. Sebelum recovery,
otorisasi harus diberikan melalui proses terpisah, akses `docker exec` dan
kredensial database dibatasi sementara kepada operator yang disetujui, dan
operator wajib mencatat identitasnya, referensi persetujuan/tiket, target,
alasan, waktu, dan hasil pada audit operasional eksternal yang access-controlled.
Jangan catat password sementara, hash, token, atau secret. Jika kontrol akses
atau pencatatan eksternal tersebut tidak tersedia, jangan jalankan recovery.

Pastikan output tidak diarahkan ke file, pipeline, atau sistem logging.
Operator memasukkan email akun target, alasan pemulihan non-secret, lalu mengetik tepat
`RECOVER <email>` untuk mengonfirmasi. CLI menampilkan environment, fingerprint
database, dan akun sebelum meminta konfirmasi. Tidak ada opsi CLI untuk melewati
guard.

Setelah transaksi password dan audit berhasil commit, CLI menampilkan password
sementara satu kali pada terminal. Password memakai hash SITARA, tidak masuk
argumen, environment, file, log, atau audit metadata, dan mewajibkan perubahan
saat login. Semua sesi aktif akun target dicabut pada transaksi yang sama.
Audit event `user.password_recovered` mencatat aktor `SYSTEM`, target, alasan,
dan waktu kejadian tanpa password atau hash.

Jika validasi, update, audit, atau commit gagal, transaksi dibatalkan dan CLI
tidak menampilkan password sementara. Jika terminal terputus sesudah commit
sehingga password tidak dapat dibaca, jangan mencari password di log atau file;
otorisasi ulang lalu jalankan pemulihan baru, yang akan mengganti password lagi
dan mencabut seluruh sesi aktif. Setelah login, segera tetapkan password baru
dan verifikasi bahwa sesi lama tidak berlaku. CLI tidak dijalankan pada tahap
implementasi atau pengujian fitur ini.
