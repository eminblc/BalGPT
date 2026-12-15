# BalGPT

Bir mesajlaşma kanalı üzerinden görev alan kişisel asistan. Python API istekleri ve yetki denetimlerini yönetir. Node.js köprüsü seçilen kodlama aracını çalıştırır.

## Kurulum

1. Python 3.12 ve Node.js kurulu bir makinede depo kökünü açın.
2. Sistem hizmeti kurmadan bağımlılıkları ve yerel ayarları hazırlamak için `bash install.sh --no-systemd` çalıştırın. Linux üzerinde hizmet kurulumu için `bash install.sh`, Docker kurulumu için `bash install.sh --docker` kullanın. Kurulum sırasında bağımlılık indirmek için internet bağlantısı gerekebilir.
3. Sihirbazda kullanacağınız mesajlaşma kanalını ve model sağlayıcısını seçin. Karşılık gelen erişim bilgilerini yerel ortamda tanımlayın. Kullanılmayan yetenekleri kapalı tutun.

## Yapılandırma ve sınırlar

Ayar adları ve varsayılanlar [örnek dosyada](scripts/backend/.env.example) bulunur. Gerçek değerleri yalnızca yerel `scripts/backend/.env` içinde tutun. Bu dosyayı, günlükleri, oturum verilerini ve yedekleri Git’e eklemeyin.

API ile köprünün dahili uçlarını internete açmayın. Komut çalıştırma ve dosya erişimi için [güvenlik kurallarını](GUARDRAILS.md) inceleyin. Sağlayıcı hesabının erişim sınırları ve ücretleri ayrıca geçerlidir.

## Kontroller

Kurulumdan sonra depo kökünden çalıştırın. Python testleri için sanal ortamda `pytest` ile test bağımlılıkları bulunmalıdır.

```sh
python3 scripts/agents_md_sync.py --check
(cd scripts && backend/venv/bin/python -m pytest tests/)
(cd scripts/claude-code-bridge && npm test)
```

[Lisans](LICENSE)
