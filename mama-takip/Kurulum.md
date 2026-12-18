# Gallus Mama POS • Kamera ve temizlik

**Yalnız Gallus Mama POS'u açın.** Kurulu sürüm Windows Başlat menüsündedir. Taşınabilir Gallus-Mama-POS.exe aynı işlevleri içerir. Aynı anda iki kopya açmayın.

## Tapo C200 • bir defalık ayar

1. POS içinde **F8** tuşuna basın veya Kamera düğmesine tıklayın. Bu bilgisayarda kamera adresi önceden dolduruldu. Başka bilgisayarda özel ağdaki IPv4 adresini girin. Varsayılan bağlantı TCP 554, ana akış stream1. Alt akış için stream2 seçilebilir.
2. Tapo DVR/NAS kamera hesabındaki kullanıcı adını ve parolayı ayrı alanlara olduğu gibi yazın. Özel işaretleri uygulama kodlar. Kameranın uygulama hesabı farklı olabilir. Kimlik bilgileri sohbet, Git veya komut satırına yazılmamalıdır.
3. E:\MamaVideo veya erişimi kısıtlı, yeterli boş alanı olan yerel klasör seçin. **Kaydet ve bağlan** düğmesine basın. Durumda Canlı ve Kayıt açık ifadelerini kontrol edin. F8 penceresini kapatabilirsiniz.
4. Sonraki POS açılışlarında kayıt otomatik başlar. Kayıt duraklatma o oturum içindir. Bağlantı kesilince sistem yeniden dener. POS kapalıyken kayıt yapılmaz. Hesap Electron safeStorage ile Windows DPAPI üzerinden kullanıcıya bağlı şifrelenir. Parola yeniden gösterilmez. Video ve olay kayıtları şifrelenmez. Aynı Windows kullanıcısına erişimi sınırlayın.

401 yanıtında DVR/NAS kamera hesabını doğrulayın. Zaman aşımında IP adresini ve yerel ağı kontrol edin. Akış başlamazsa VLC’yi kapatıp stream2 deneyin. Kayıt bekliyorsa diski ve yazma iznini kontrol edin. Duraklatma, yeniden başlatma ve kesintiler boşluğa neden olabilir.

## Temizlik ve kanıt

Varsayılan TSİ saatleri 09.00, 12.00 ve 18.50. F8 içindeki Temizlik saatleri ve bölgeler bölümünde değiştirin. POS’un açık olduğu tur dakikasında ortada çift sesle pencere açılır. Geçmişte kaçırılan turlar açılışta oluşturulmaz. O gün daha önce tetiklenmiş açık turlar korunur. Çarpı ve erteleme iki dakika sonra tekrar hatırlatır. Satış ekranı kullanılabilir.

Mağaza zemini, dış giriş ve masa görevlerini ayrı ayrı işaretleyin. Tur için uygun, kapanmış son kaydın en fazla 30 saniyelik bölümünü **İzle** ile sonuna kadar izleyin. Yalnız görüntü yeterliyse onaylayın. Üç işaret ve video kabulü birlikte OK verir. Kayıt yoksa tur eksik kalır. Kayıt açıkken yaklaşık bir dakika bekleyip Son kaydı getir seçeneğini kullanın. Kullanılan kayıt turdan en erken 10 dakika önce kapanmış, en fazla 15 dakika önce tamamlanmış olmalıdır. Sonradan kaydedilmiş görüntü işin yapıldığı anı göstermeyebilir.

Hareket ve zeminde yaklaşık 90 saniye kalan görüntü değişikliği yalnız kontrol önerisidir. Ek değişim uyarısı en fazla saatte bir verilir. Işık, gölge, kalabalık, nesneler ve kadraj sonucu etkiler. Uygulama kir veya işin tamamlandığı konusunda otomatik karar vermez.

## Kayıtlar, satış ve uyarılar

F8 ekranında bugünkü giriş sayısını, disk alanını, canlı görüntüyü ve arşivi görebilirsiniz. Aramaya YYYY-AA-GG SS:DD, olay veya ziyaret numarası yazın. Arşiv listesi ilk 250 sonucu gösterir. Sürekli kayıt için tek RTSP akışının sıkıştırılmış video paketleri anahtar kareden başlayarak yeniden kodlanmadan yaklaşık bir dakikalık sessiz MKV dosyalarına yazılır. Kayıt listesinde dosya bitiş saati kullanılır. Arşiv oynatması Windows varsayılan oynatıcısını kullanır. Ses, kesintisiz erişim ve tüm karelerin ağdan gelmesi garanti edilemez. 2 Mbit/sn için 72 saatte yaklaşık 65 GB gerekir.

Başlangıçta ve beş dakikada bir yalnız bu uygulamanın owned.sqlite kaydında kimliği doğrulanan, tamamlanalı 72 saati geçmiş MKV ve MP4 dosyaları silinir. Yedekler, ilgisiz dosyalar, eski AVI dosyaları, değişmiş veya tamamlanmamış kayıtlar ve olay metinleri kapsam dışındadır. Kapalıyken temizlik sonraki açılışa kalır. Dosyası silinen olayın metni kalabilir.

Kapı çizgisinde soldan sağa geçiş giriş sayılır. Kamera sabit olmalıdır. Bölgeler 800×450 üzerinde x,y,en,boy şeklindedir. HOG tam boy kişi takibi ve beyaz poşet için HSV renk eşiği yaklaşık sonuç verir. Raf değişimi ürün çeşidi ve adedini belirlemez. Örtülme ve personel sayımı etkiler. Poşet teslimi, ziyaretçi ve satış ilişkisi doğrulanmış değildir. Uyarılar elle incelenmelidir.

POS’un son 50 işleminden aktif mağaza satışları değerlendirilir. Peşinatsız yeni veresiye dahildir. Tahsilat, iptal, çevrimiçi sipariş ve yazıcı durumu dahil değildir. Ziyaretin son 180 saniyesi ile ayarlanabilir çıkış sonrası süre kullanılır. Kesinti ve kuyruk ayrıca işaretlenir. Olay klibi yeterli görüntü varsa 15 saniye önce ve sonra 800×450, 5 kare/sn MP4 biçiminde hazırlanır.

WhatsApp varsayılan olarak kapalıdır. Meta Cloud API için POS sürecine MAMA_TOKEN, MAMA_PHONE_ID, MAMA_TO ve MAMA_VERSION değerleri güvenli biçimde sağlanmalı, F8 kutusu etkinleştirilmelidir. Satış bulunamadı adayında hazır klip ve zaman damgası gönderimi denenir. Serbest video mesajı izni gerekir. Şablon, teslim teyidi veya kalıcı tekrar kuyruğu yoktur.
