from parbaked.auth.passwords import hash_password, verify_password


def test_hash_verify_roundtrip() -> None:
    h = hash_password("hunter2-but-longer")
    assert verify_password("hunter2-but-longer", h)
    assert not verify_password("wrong", h)


def test_verify_empty_hash_returns_false() -> None:
    assert verify_password("anything", "") is False


def test_verify_garbage_hash_returns_false() -> None:
    assert verify_password("anything", "not-a-valid-bcrypt-hash") is False
