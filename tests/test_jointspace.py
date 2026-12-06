"""JointSpace input: the pure core, and the client against a fake TV.

Loaded through tests/engine_harness.py, so the pure part also runs in the nix
shell without Home Assistant. The client tests need ``ha-philipsjs`` (venv/CI).
"""

from __future__ import annotations

import pytest

from tests import fake_tv
from tests.engine_harness import jointspace as js

Topology = js.Topology
T464 = Topology(left=4, top=6, right=4, bottom=0)
T4 = Topology(left=2, top=4, right=2, bottom=4)


# ---------------------------------------------------------------------------
# Topology
# ---------------------------------------------------------------------------


class TestParseTopology:
    def test_documented_example(self):
        t = js.parse_topology({"layers": 2, "left": 4, "top": 6, "right": 4, "bottom": 0})
        assert t == Topology(left=4, top=6, right=4, bottom=0, layers=2)

    def test_counts_as_strings(self):
        t = js.parse_topology({"layers": "1", "left": "4", "top": "8", "right": "4", "bottom": "0"})
        assert (t.left, t.top, t.right, t.bottom, t.layers) == (4, 8, 4, 0, 1)

    def test_missing_side_is_empty(self):
        assert js.parse_topology({"top": 5}).as_dict() == {
            "layers": 1,
            "left": 0,
            "top": 5,
            "right": 0,
            "bottom": 0,
        }

    @pytest.mark.parametrize(
        "payload",
        [
            None,
            [],
            "nope",
            {},
            {"left": 0, "top": 0, "right": 0, "bottom": 0},
            {"top": -1},
            {"top": "many"},
            {"top": 2.5},
            {"top": True},
            {"top": 100000},
            {"top": None},
        ],
    )
    def test_invalid(self, payload):
        with pytest.raises(ValueError):
            js.parse_topology(payload)


# ---------------------------------------------------------------------------
# Geometry
# ---------------------------------------------------------------------------


class TestGeometry:
    def test_pixels_run_clockwise_from_the_top_left_corner(self):
        # top: left to right
        assert js.pixel_point("top", 0, 4) < js.pixel_point("top", 3, 4) < 1
        # right: top to bottom
        assert 1 < js.pixel_point("right", 0, 2) < js.pixel_point("right", 1, 2) < 2
        # bottom: right to left
        assert 2 < js.pixel_point("bottom", 0, 4) < js.pixel_point("bottom", 3, 4) < 3
        # left: bottom to top, ending back at the top-left corner
        assert 3 < js.pixel_point("left", 0, 2) < js.pixel_point("left", 1, 2) < 4

    def test_pixel_sits_in_the_middle_of_its_stretch(self):
        assert js.pixel_point("top", 0, 4) == pytest.approx(0.125)
        assert js.pixel_point("left", 1, 2) == pytest.approx(3.75)

    @pytest.mark.parametrize(
        ("degrees", "point"),
        [
            (0, 0.5),  # top centre
            (45, 1.0),  # top-right corner
            (90, 1.5),  # right centre
            (135, 2.0),  # bottom-right corner
            (180, 2.5),  # bottom centre
            (225, 3.0),  # bottom-left corner
            (270, 3.5),  # left centre
            (315, 0.0),  # top-left corner
        ],
    )
    def test_eight_directions(self, degrees, point):
        assert js._distance(js.bearing_point(degrees), point) == pytest.approx(0, abs=1e-9)

    def test_every_degree_lands_on_the_border_in_order(self):
        points = [js.bearing_point(d) for d in range(360)]
        assert all(0 <= p < 4 for p in points)
        # clockwise and monotonic from the top-left corner (315 degrees)
        walked = [(p - js.bearing_point(315)) % 4 for p in points[315:] + points[:315]]
        assert walked == sorted(walked)

    def test_between_directions(self):
        # 22.5 degrees: on the top edge, between its centre and the corner
        assert 0.5 < js.bearing_point(22.5) < 1.0

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("auto", None),
            (None, None),
            ("", None),
            ("north", None),
            (True, None),
            ("360", None),
            (-1, None),
            ("0", 0.0),
            ("45", 45.0),
            (359, 359.0),
            ("172.5", 172.5),
        ],
    )
    def test_parse_position(self, value, expected):
        assert js.parse_position(value) == expected


class TestPixelsNear:
    def test_top_centre(self):
        # 6 pixels on top, 1/6 apart: the window holds the middle ones
        assert js.pixels_near(T464, 0.5) == (("top", 1), ("top", 2), ("top", 3), ("top", 4))

    def test_corner_takes_both_sides(self):
        near = js.pixels_near(T464, js.bearing_point(45))
        assert near == (("top", 4), ("top", 5), ("right", 0))

    def test_side_centre(self):
        assert js.pixels_near(T464, js.bearing_point(270)) == (("left", 1), ("left", 2))

    def test_window_wraps_around_the_top_left_corner(self):
        near = js.pixels_near(T464, js.bearing_point(315))
        assert near == (("top", 0), ("top", 1), ("left", 3))

    def test_missing_side_falls_back_to_the_nearest_pixels(self):
        # No bottom pixels: "below" becomes the lower ends of both sides
        assert js.pixels_near(T464, js.bearing_point(180)) == (("right", 3), ("left", 0))

    def test_sparse_side_still_yields_a_pixel(self):
        one = Topology(left=0, top=1, right=0, bottom=0)
        assert js.pixels_near(one, js.bearing_point(180)) == (("top", 0),)

    def test_four_sided(self):
        assert js.pixels_near(T4, js.bearing_point(180)) == (("bottom", 1), ("bottom", 2))


class TestResolveLights:
    def test_auto_spreads_along_the_top_in_order(self):
        resolved = js.resolve_lights(T464, ["auto", "auto", "auto"])
        assert resolved == [
            (("top", 0), ("top", 1), ("top", 2)),
            (("top", 1), ("top", 2), ("top", 3), ("top", 4)),
            (("top", 3), ("top", 4), ("top", 5)),
        ]

    def test_single_auto_light_is_centred(self):
        assert js.resolve_lights(T464, [None]) == [js.pixels_near(T464, 0.5)]

    def test_directions_and_auto_mix(self):
        resolved = js.resolve_lights(T464, ["270", "auto", "90"])
        assert resolved[0] == (("left", 1), ("left", 2))
        assert resolved[1] == js.pixels_near(T464, 0.5)
        assert resolved[2] == (("right", 1), ("right", 2))

    @pytest.mark.parametrize("positions", [["270", "90", "auto"], ["auto", "270", "90"]])
    def test_single_auto_light_is_centred_wherever_it_is_in_the_list(self, positions):
        resolved = js.resolve_lights(T464, positions)
        assert resolved[positions.index("auto")] == js.pixels_near(T464, 0.5)

    def test_auto_lights_split_the_top_edge_among_themselves(self):
        resolved = js.resolve_lights(T464, ["270", "auto", "90", "auto", "180"])
        assert resolved[1] == js.pixels_near(T464, 0.25)  # left half of the top edge
        assert resolved[3] == js.pixels_near(T464, 0.75)  # right half
        assert resolved[1] != resolved[3]
        # the same two lights without the directed ones around them
        assert [resolved[1], resolved[3]] == js.resolve_lights(T464, ["auto", "auto"])

    def test_lights_may_share_a_direction(self):
        resolved = js.resolve_lights(T464, ["90", "90"])
        assert resolved[0] == resolved[1]

    def test_unknown_value_is_auto(self):
        assert js.resolve_lights(T464, ["sideways"]) == js.resolve_lights(T464, ["auto"])

    def test_any_degree_is_accepted(self):
        assert all(js.resolve_lights(T464, [str(d)])[0] for d in range(360))


# ---------------------------------------------------------------------------
# Colours
# ---------------------------------------------------------------------------


class TestParseMeasured:
    def test_reads_layer1(self):
        payload = fake_tv.measured((10, 20, 30))
        payload["layer2"] = fake_tv.measured((1, 1, 1))["layer1"]
        pixels = js.parse_measured(payload, T464)
        assert len(pixels) == 14
        assert set(pixels.values()) == {(10, 20, 30)}

    def test_other_layer_name_when_layer1_is_absent(self):
        payload = {"layerA": fake_tv.measured((5, 6, 7))["layer1"]}
        assert js.parse_measured(payload, T464)[("top", 0)] == (5, 6, 7)

    def test_skips_what_it_cannot_use(self):
        payload = {
            "layer1": {
                "left": {"0": {"r": 1, "g": 2, "b": 3}, "x": {"r": 1, "g": 1, "b": 1}},
                "top": {
                    "0": {"r": 300, "g": -5, "b": 12.7},  # clamped
                    "1": {"r": 1, "g": 2},  # incomplete
                    "2": "red",
                    "3": {"r": "1", "g": 2, "b": 3},
                    "99": {"r": 1, "g": 2, "b": 3},  # not in the topology
                },
                "right": [],
                "bottom": {},
            }
        }
        assert js.parse_measured(payload, T464) == {
            ("left", 0): (1, 2, 3),
            ("top", 0): (255, 0, 12),
        }

    @pytest.mark.parametrize(
        "payload", [None, [], {}, {"layer1": {}}, {"layer1": {"top": {}}}, {"layer1": "x"}]
    )
    def test_invalid(self, payload):
        with pytest.raises(ValueError):
            js.parse_measured(payload, T464)


class TestColours:
    def test_mean_of_the_window(self):
        pixels = {("left", 1): (10, 0, 100), ("left", 2): (30, 0, 201)}
        assert js.light_colors(pixels, [(("left", 1), ("left", 2))]) == [(20, 0, 150)]

    def test_missing_pixels_are_left_out_of_the_mean(self):
        pixels = {("left", 1): (10, 20, 30)}
        assert js.light_colors(pixels, [(("left", 1), ("left", 2))]) == [(10, 20, 30)]

    def test_light_without_any_pixel_gets_nothing(self):
        assert js.light_colors({("top", 0): (1, 1, 1)}, [(("left", 1),)]) == [None]

    def test_is_black(self):
        assert js.is_black({("top", 0): (0, 0, 0), ("top", 1): (7, 7, 7)})
        assert not js.is_black({("top", 0): (0, 0, 0), ("top", 1): (0, 8, 0)})


class TestDeadband:
    def test_first_colour_goes_through_as_16_bit_rgb_keyed_by_light_id(self):
        channels = js.Deadband().filter([(255, 0, 1), None, (0, 0, 0)])
        assert [(c.channel_id, c.r, c.g, c.b) for c in channels] == [
            (1, 65535, 0, 257),
            (3, 0, 0, 0),
        ]

    def test_small_changes_are_dropped(self):
        band = js.Deadband()
        band.filter([(100, 100, 100)])
        assert band.filter([(107, 93, 100)]) == []

    def test_one_channel_moving_enough_sends_the_light(self):
        band = js.Deadband()
        band.filter([(100, 100, 100), (50, 50, 50)])
        channels = band.filter([(100, 108, 100), (50, 50, 50)])
        assert [c.channel_id for c in channels] == [1]

    def test_slow_drift_is_measured_from_the_last_colour_sent(self):
        band = js.Deadband()
        band.filter([(100, 100, 100)])
        assert band.filter([(104, 100, 100)]) == []
        assert len(band.filter([(108, 100, 100)])) == 1

    def test_reset_resends_everything(self):
        band = js.Deadband()
        band.filter([(100, 100, 100)])
        band.reset()
        assert len(band.filter([(100, 100, 100)])) == 1


# ---------------------------------------------------------------------------
# Client against the fake TV
# ---------------------------------------------------------------------------


@pytest.fixture
async def tv(monkeypatch):
    haphilipsjs = pytest.importorskip("haphilipsjs")
    fake = fake_tv.FakeTV()
    port = await fake.start()
    monkeypatch.setattr(haphilipsjs, "HTTP_PORT", port)
    monkeypatch.setattr(haphilipsjs, "HTTPS_PORT", fake_tv.closed_port())
    yield fake
    await fake.stop()


@pytest.fixture
async def client(tv):
    c = js.JointSpaceClient("127.0.0.1", *tv.paired())
    yield c
    await c.close()


class TestClient:
    async def test_system_finds_the_tv_and_its_needs(self, tv, client):
        system = await client.system()
        assert system["name"] == "Fake TV"
        assert client.secured is False
        assert client.needs_pairing is True

    async def test_tv_without_pairing(self, tv):
        tv.pairing = False
        client = js.JointSpaceClient("127.0.0.1")
        await client.system()
        assert client.needs_pairing is False
        assert await client.topology() == Topology(left=4, top=6, right=4, bottom=0)
        await client.close()

    async def test_reads_with_digest_and_reuses_the_challenge(self, tv, client):
        await client.system()
        topology = await client.topology()
        assert topology == Topology(left=4, top=6, right=4, bottom=0)
        for _ in range(3):
            pixels = await client.measured(topology)
        assert pixels[("top", 0)] == (200, 100, 50)
        assert tv.challenges == 1

    async def test_pairing(self, tv):
        client = js.JointSpaceClient("127.0.0.1")
        await client.system()
        state = await client.pair_request()
        username, password = await client.pair_grant(state, fake_tv.PIN)
        assert (username, password) == (tv.username, tv.password)
        assert client.credentials == (username, password)
        assert await client.topology()
        await client.close()

    async def test_wrong_pin(self, tv):
        client = js.JointSpaceClient("127.0.0.1")
        await client.system()
        state = await client.pair_request()
        with pytest.raises(js.TVAuthError):
            await client.pair_grant(state, "0000")
        await client.close()

    async def test_wrong_credentials(self, tv):
        tv.paired()
        client = js.JointSpaceClient("127.0.0.1", "device", "wrong")
        await client.system()
        with pytest.raises(js.TVAuthError):
            await client.topology()
        await client.close()

    async def test_one_404_does_not_silence_the_endpoint(self, tv, client):
        await client.system()
        topology = await client.topology()
        tv.status["ambilight/measured"] = 404
        with pytest.raises(js.TVBadResponse):
            await client.measured(topology)
        del tv.status["ambilight/measured"]
        assert await client.measured(topology)

    async def test_error_status(self, tv, client):
        await client.system()
        tv.status["ambilight/topology"] = 503
        with pytest.raises(js.TVBadResponse):
            await client.topology()

    async def test_unusable_bodies(self, tv, client):
        await client.system()
        tv.topology = {"left": 0, "top": 0, "right": 0, "bottom": 0}
        with pytest.raises(js.TVBadResponse):
            await client.topology()
        tv.measured = {"layer1": {"top": {}}}
        with pytest.raises(js.TVBadResponse):
            await client.measured(Topology(left=4, top=6, right=4, bottom=0))
        tv.measured = "Context Service not started"
        with pytest.raises(js.TVBadResponse):
            await client.measured(Topology(left=4, top=6, right=4, bottom=0))

    async def test_stalled_tv_times_out(self, tv, client, monkeypatch):
        await client.system()
        topology = await client.topology()
        monkeypatch.setattr(js, "REQUEST_TIMEOUT", 0.05)
        tv.delay["ambilight/measured"] = 1.0
        with pytest.raises(js.TVTimeout):
            await client.measured(topology)
        del tv.delay["ambilight/measured"]
        assert await client.measured(topology)

    async def test_unreachable_tv(self, tv, monkeypatch):
        import haphilipsjs

        monkeypatch.setattr(haphilipsjs, "HTTP_PORT", fake_tv.closed_port())
        client = js.JointSpaceClient("127.0.0.1")
        with pytest.raises(js.TVUnreachable):
            await client.system()
        await client.close()


async def test_client_without_the_library_fails_cleanly(monkeypatch):
    """The module loads without ha-philipsjs (plain test shell); only the client needs it."""
    monkeypatch.setattr(js, "haphilipsjs", None)
    client = js.JointSpaceClient("127.0.0.1")
    with pytest.raises(js.TVError, match="not installed"):
        await client.system()
    with pytest.raises(js.TVError, match="not installed"):
        await client.topology()


class TestUnexpectedAnswers:
    """Anything the library or the TV throws must come out as a TVError."""

    async def test_system_without_features(self, tv, client):
        tv.pairing = False
        tv.system = {"name": "Odd TV", "featuring": None}
        system = await client.system()
        assert system["name"] == "Odd TV"
        assert client.needs_pairing is False
        assert client.secured is False
        assert await client.topology()

    async def test_system_with_odd_feature_types(self, tv, client):
        tv.pairing = False
        tv.system = {"name": "Odd TV", "featuring": {"systemfeatures": "none"}}
        await client.system()
        assert client.needs_pairing is False

    async def test_system_field_that_cannot_be_decrypted(self, tv, client):
        tv.system = {"name": "Odd TV", "serialnumber_encrypted": "not base64 at all"}
        with pytest.raises(js.TVBadResponse, match="unexpected"):
            await client.system()

    async def test_malformed_address(self, tv):
        client = js.JointSpaceClient("[::1", *tv.paired())
        with pytest.raises(js.TVError):
            await client.system()
        with pytest.raises(js.TVError):
            await client.topology()
        await client.close()

    async def test_needs_pairing_before_any_answer(self):
        assert js.JointSpaceClient("127.0.0.1").needs_pairing is False


class TestForcedHttp:
    """`use_http` (manual testing): plain HTTP even when the TV asks for HTTPS."""

    @pytest.fixture
    def secured_tv(self, tv):
        tv.system = {
            "name": "Secured TV",
            "featuring": {
                "systemfeatures": {
                    "pairing_type": "digest_auth_pairing",
                    "secured_transport": "true",
                }
            },
        }
        return tv

    async def test_tv_asking_for_https_is_asked_over_https(self, secured_tv, client):
        await client.system()  # answered over HTTP; HTTPS is closed in this fixture
        assert client.secured is True
        with pytest.raises(js.TVUnreachable):
            await client.topology()
        assert secured_tv.count("ambilight/topology") == 0

    async def test_use_http_really_uses_http(self, secured_tv, client):
        await client.system()
        client.use_http()
        assert client.secured is False
        assert await client.topology()
        assert client._tv._url("ambilight/measured").startswith("http://127.0.0.1:")
        assert secured_tv.count("ambilight/topology") >= 1
        # the stored description still says what the TV said
        assert client.needs_pairing is True
