"""RemoteIpRateLimiter — per-IP + global circuit breaker testleri (REMOTE-7)."""
from backend.guards.remote_ip_rate_limiter import RemoteIpRateLimiter


def test_allows_within_per_ip_limit():
    rl = RemoteIpRateLimiter(max_per_ip_per_minute=5, max_global_per_minute=100)
    for _ in range(5):
        assert rl.check_ip("1.2.3.4") is True


def test_blocks_when_per_ip_limit_exceeded():
    rl = RemoteIpRateLimiter(max_per_ip_per_minute=3, max_global_per_minute=100)
    for _ in range(3):
        rl.check_ip("1.2.3.4")
    assert rl.check_ip("1.2.3.4") is False


def test_different_ips_independent():
    rl = RemoteIpRateLimiter(max_per_ip_per_minute=2, max_global_per_minute=100)
    rl.check_ip("1.2.3.4")
    rl.check_ip("1.2.3.4")
    # 1.2.3.4 doldu, farklı bir IP etkilenmemeli
    assert rl.check_ip("5.6.7.8") is True


def test_global_circuit_breaker_independent_of_per_ip():
    """Global sınır, tek bir IP'nin limitinden bağımsız — tüm IP'lerin toplamını sayar."""
    rl = RemoteIpRateLimiter(max_per_ip_per_minute=100, max_global_per_minute=3)
    assert rl.check_global() is True
    assert rl.check_global() is True
    assert rl.check_global() is True
    assert rl.check_global() is False


def test_global_and_per_ip_checked_independently():
    """check_ip ve check_global birbirinden bağımsız sayaçlar tutar."""
    rl = RemoteIpRateLimiter(max_per_ip_per_minute=1, max_global_per_minute=100)
    assert rl.check_ip("1.2.3.4") is True
    assert rl.check_ip("1.2.3.4") is False
    # Global sayaç ayrı tutulduğu için hâlâ serbest
    assert rl.check_global() is True
