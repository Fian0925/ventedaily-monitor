# Setup Ventedaily Stock Monitor

1. Buat bot melalui [@BotFather](https://t.me/BotFather). Mulai percakapan dengan bot dan gunakan respons `getUpdates` untuk memperoleh ID chat admin.
2. Siapkan environment variable di host bot. Isi `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `SUPABASE_URL`, dan `SUPABASE_SECRET_KEY` (atau `SUPABASE_SERVICE_ROLE_KEY` untuk kunci JWT lama). Simpan kunci server di host bot. Atur `QRIS_STATIC_PAYLOAD` untuk menerima pembayaran. `PAYMENT_ADMIN_CHAT_ID` opsional dan default-nya mengikuti `TELEGRAM_CHAT_ID`.
3. Jalankan [supabase_setup.sql](supabase_setup.sql) di Supabase SQL Editor sebagai pemilik database. Skrip bisa dijalankan ulang, mempertahankan data lama, dan mengaktifkan RLS pada tabel bot. Siapkan akses kunci server sebelum menjalankannya. Untuk instalasi baru, buat paket aktif melalui `/paketadd` sebelum menerima pembayaran.
4. Jalankan [migrasi promo langganan](supabase/migrations/20261221041114_subscription_promotions.sql) sebelum menjalankan versi bot ini. Migrasi menambah fungsi harga dan tagihan yang dipakai semua paket. Harga lama tetap berlaku sampai admin mengatur promo.
5. Jalankan [migrasi rekap harian](supabase/migrations/20261221050011_daily_stock_closes.sql) setelah migrasi utama. Supabase menyimpan status per varian dari siklus pemantauan yang berhasil.
6. Jalankan `pip install -r requirements.txt` dan `python monitor.py`. Untuk deploy yang sudah berjalan, hentikan proses bot lama sebelum menjalankan migrasi, lalu nyalakan versi ini dengan konfigurasi server di atas.
7. Jalankan tes lokal dengan `python -m unittest discover -s tests`.

Jika ada invoice lama berstatus `processing`, cocokkan mutasi dan masa aktif pengguna sebelum mengubah statusnya. Versi lama bisa terhenti setelah menambah masa aktif. Invoice yang menunggu verifikasi dan belum memiliki penanda pengiriman dapat memunculkan pengingat admin setelah deploy.

## Rekap harian

Bot mengirim **Rekap Harian** otomatis setiap pukul 18.00 WIB ke semua akun aktif, termasuk pada hari tanpa perubahan. Ketik `/rekap` untuk membukanya lagi. Saat bot hidup kembali setelah pukul 18.00 WIB pada hari yang sama, pengiriman dilanjutkan untuk akun yang belum mendapat giliran. Bot mencatat giliran sebelum mengirim melalui kunci unik di `subscription_reminders` dengan penanda `daily_recap` dan waktu penutupan berikutnya. Jika Telegram membatasi laju, bot mencoba lagi hingga dua kali. Jika Telegram tidak memberi kepastian penerimaan, bot menghindari pengiriman ulang agar pesan tidak ganda.

Khusus hari pertama, jika belum ada penutupan kemarin dan ada data awal yang disimpan di `stock_snapshot` dengan ID `rekap-start-YYYY-MM-DD`, laporan memakai jam aktual data awal tersebut. Setelah itu rekap membandingkan dua penutupan berturut-turut. Setiap penutupan memakai data terbaru yang tersimpan antara 17.45 dan 18.00 WIB. Bot menunjukkan jam pencatatan sebenarnya. Sebelum pukul 18.00, laporan terbaru berakhir kemarin. Supabase menyimpan 35 hari kalender. Bila salah satu penutupan hilang, bot memberi tahu tanggal yang belum tersedia dan tidak melompati hari tersebut.

Perbandingan mengikuti urutan Habis → Ready → Aman. Varian yang kembali ke status awal tidak muncul. Varian baru dan varian yang hilang dari katalog punya kelompok tersendiri. Gunakan filter atau unduh CSV untuk memeriksa seluruh daftar saat memperbarui stok toko. CSV ini merupakan daftar perubahan, bukan templat impor marketplace. Ringkasan aktivitas pagi dan `/perubahan` tetap menampilkan riwayat kejadian.

## Promo langganan

Di chat pribadi, admin pembayaran membuka **Menu Admin → Kelola Promo → pilih paket → Buat promo**. Pilih semua pengguna atau pembelian pertama (belum ada tagihan lunas, termasuk pengguna trial). Isi harga promo, tanggal mulai, tanggal terakhir, dan kuota. Ketik `hari ini` atau tanggal `DD/MM/YYYY`. Hari terakhir berlaku sampai 23.59 WIB. Kuota `0` berarti tanpa batas. Periksa ringkasan sebelum menyimpan.

Satu paket memiliki satu promo pada satu waktu. **Edit promo** mempertahankan kuota yang terpakai. Ketik `-` untuk mempertahankan satu nilai. **Jeda** menghentikan promo untuk tagihan baru. Setelah promo selesai, admin dapat membuat promo baru dengan hitungan baru. Pengguna bisa menebus setiap promo satu kali.

Harga dan kuota diperiksa ulang saat tagihan dibuat. Tagihan promo mengunci harga selama 30 menit meski promo berakhir lebih awal. Pembeli harus menekan **Saya Sudah Bayar** sebelum tenggat. Pengajuan yang menunggu verifikasi tetap memakai kuota. Tagihan yang dibatalkan, ditolak, atau melewati tenggat sebelum diajukan melepaskan kuota. QRIS dibuat dari QR statis sehingga gambar yang disimpan masih bisa dipindai. Jika transfer terjadi setelah tenggat, periksa dana secara manual dan bantu pelanggan melalui admin.

## Telegram Mini App

1. Jalankan [mini_app_setup.sql](mini_app_setup.sql) setelah migrasi Supabase utama. Skrip menambah tabel pantauan varian dan antrean notifikasi restock.
2. Pada Render Web Service, bot memakai `RENDER_EXTERNAL_URL` untuk membuka rute `/mini/`. Bila memakai hosting lain atau domain khusus, atur `MINI_APP_URL` ke URL HTTPS lengkap yang mengarah ke rute `/mini/`.
3. Deploy versi ini. Buka chat pribadi dengan bot, ketik `/dashboard`, lalu tekan **Buka Dashboard**. Pengguna trial dan pelanggan aktif dapat memakai data asli. Membuka URL langsung di browser akan menampilkan demo dengan data contoh.
