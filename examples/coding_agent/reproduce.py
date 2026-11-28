"""Small issue-specific regression check, independent of the candidate patch."""
from sympy import Basic, Symbol

for obj in (Basic(), Symbol("s")):
    assert not hasattr(obj, "__dict__"), f"{type(obj).__name__} unexpectedly has __dict__"
    try:
        obj.unexpected_attribute = 1
    except AttributeError:
        pass
    else:
        raise AssertionError(f"{type(obj).__name__} accepts arbitrary attributes")
assert Symbol("x") + Symbol("x") == 2 * Symbol("x")
print("Issue regression check passed")
