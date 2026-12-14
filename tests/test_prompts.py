from sayagaki.prompts import ADJUDICATOR_SYSTEM, SCOUT_SYSTEM


def test_scout_does_not_treat_unknown_action_tags_as_defects() -> None:
    assert "uses: owner/action@vN" in SCOUT_SYSTEM
    assert "Unknown-to-you versions are" in SCOUT_SYSTEM
    assert "not defects" in SCOUT_SYSTEM


def test_adjudicator_drops_unknown_action_pins() -> None:
    assert "unseen @vN tag" in ADJUDICATOR_SYSTEM
    assert "broken action path" in ADJUDICATOR_SYSTEM
