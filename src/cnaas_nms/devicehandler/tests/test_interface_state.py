import pytest
from nornir.core import Nornir
from nornir.core.inventory import Defaults, Groups, Host, Hosts, Inventory
from nornir.core.task import Result
from nornir.plugins.runners import SerialRunner

import cnaas_nms.devicehandler.interface_state as interface_state
from cnaas_nms.app_settings import app_settings
from cnaas_nms.db.device import Device, DeviceState, DeviceType
from cnaas_nms.db.interface import Interface, InterfaceConfigType
from cnaas_nms.db.session import sqla_session
from cnaas_nms.devicehandler.interface_state import bounce_interfaces, bounce_task, junos_bounce_task

# The two halves a bounce pushes, named here rather than imported so that
# renaming one in the source is caught instead of followed.
BOUNCE_DOWN = "bounce-down.j2"
BOUNCE_UP = "bounce-up.j2"

WORKING_DOWN = "interface {{ interfaces|join(',') }}\n  shutdown\n"
WORKING_UP = "interface {{ interfaces|join(',') }}\n  no shutdown\n"


@pytest.fixture
def template_repo(tmp_path, monkeypatch):
    """A template repository holding a usable pair of bounce templates for eos."""
    monkeypatch.setattr(app_settings, "TEMPLATES_LOCAL", str(tmp_path))
    platform_path = tmp_path / "eos"
    platform_path.mkdir()
    (platform_path / BOUNCE_DOWN).write_text(WORKING_DOWN)
    (platform_path / BOUNCE_UP).write_text(WORKING_UP)
    return platform_path


@pytest.fixture
def bounce(monkeypatch):
    """Bounce an interface on a switch whose config pushes are recorded.

    Returns a callable that runs the real bounce task and hands back the
    configs that reached the device, so a test can tell a refused bounce from
    one that pushed a half and then gave up.
    """
    pushed = []

    def fake_napalm_configure(task, configuration=None, **kwargs):
        pushed.append(configuration)
        return Result(host=task.host, changed=True, result="")

    monkeypatch.setattr("cnaas_nms.devicehandler.interface_state.napalm_configure", fake_napalm_configure)

    def run(interfaces=["Ethernet1"]):
        result = make_nornir().run(task=bounce_task, interfaces=interfaces)
        return result["sw1"], pushed

    return run


def make_nornir():
    """A Nornir holding one managed eos switch, as the bounce expects to find."""
    host = Host(name="sw1", platform="eos", data={"managed": True})
    inventory = Inventory(hosts=Hosts({"sw1": host}), groups=Groups(), defaults=Defaults())
    return Nornir(inventory=inventory, runner=SerialRunner())


@pytest.fixture
def seed_protected_interface(postgresql):
    hostname = "pre-bounce-test"

    def remove_device():
        with sqla_session() as session:
            dev = session.query(Device).filter(Device.hostname == hostname).one_or_none()
            if dev is not None:
                session.delete(dev)

    remove_device()

    def seed(name, configtype):
        with sqla_session() as session:
            dev = session.query(Device).filter(Device.hostname == hostname).one_or_none()
            if dev is None:
                dev = Device(hostname=hostname, state=DeviceState.MANAGED, device_type=DeviceType.ACCESS)
                session.add(dev)
                session.flush()

            interface = Interface(device=dev, name=name, configtype=configtype)
            session.add(interface)

    yield seed

    remove_device()


def test_pre_bounce_refuses_an_access_uplink(monkeypatch, seed_protected_interface):
    seed_protected_interface("Ethernet1", InterfaceConfigType.ACCESS_UPLINK)
    monkeypatch.setattr(interface_state, "get_interface_states", lambda hostname: {"Ethernet1": {"is_enabled": True}})

    with pytest.raises(ValueError, match=r"Can't bounce protected port\(s\) Ethernet1 for device pre-bounce-test"):
        interface_state.pre_bounce_check("pre-bounce-test", ["Ethernet1"])


def test_pre_bounce_refuses_an_mlag_peer(monkeypatch, seed_protected_interface):
    seed_protected_interface("Ethernet2", InterfaceConfigType.MLAG_PEER)
    monkeypatch.setattr(interface_state, "get_interface_states", lambda hostname: {"Ethernet2": {"is_enabled": True}})

    with pytest.raises(ValueError, match=r"Can't bounce protected port\(s\) Ethernet2 for device pre-bounce-test"):
        interface_state.pre_bounce_check("pre-bounce-test", ["Ethernet2"])


@pytest.fixture
def bounce_device(bounce, monkeypatch):
    """Bounce through bounce_interfaces, the entry point the API calls.

    The checks needing a database and a reachable switch are replaced, leaving
    how a refusal inside the task reaches the caller.
    """
    monkeypatch.setattr("cnaas_nms.devicehandler.interface_state.pre_bounce_check", lambda *args: None)
    monkeypatch.setattr("cnaas_nms.devicehandler.interface_state.cnaas_init", make_nornir)
    return lambda interfaces=["Ethernet1"]: bounce_interfaces("sw1", interfaces)


def test_a_bounce_takes_the_interface_down_and_brings_it_back_up(template_repo, bounce):
    result, pushed = bounce(["Ethernet1"])

    assert not result.failed
    assert pushed == ["interface Ethernet1\n  shutdown\n", "interface Ethernet1\n  no shutdown\n"]


@pytest.mark.parametrize(
    "half,content",
    [
        (BOUNCE_UP, None),
        (BOUNCE_DOWN, None),
        (BOUNCE_UP, ""),
        (BOUNCE_UP, "{# nothing to do yet #}\n"),
        (BOUNCE_UP, "\n  \n"),
        (BOUNCE_UP, "{% for i in no_such_list %}interface {{ i }}\n{% endfor %}"),
        (BOUNCE_UP, "interface {% if %}\n"),
    ],
    ids=["up-missing", "down-missing", "up-empty", "up-comment-only", "up-blank", "up-loops-over-nothing", "up-broken"],
)
def test_a_bounce_that_cannot_produce_both_halves_pushes_neither(template_repo, bounce, half, content):
    # Pushing the down half and only then discovering there is no up half
    # leaves the interface disabled, which a later bounce cannot repair. So a
    # bounce that cannot produce both configs must not touch the device at all.
    if content is None:
        (template_repo / half).unlink()
    else:
        (template_repo / half).write_text(content)

    result, pushed = bounce(["Ethernet1"])

    assert result.failed
    assert pushed == []


def test_an_interval_keeps_the_interface_down_that_long(template_repo, monkeypatch):
    # The up half has to wait out the interval, or an attached device is not
    # down long enough to reboot.
    clock = [0]
    pushed_at = []

    def fake_napalm_configure(task, configuration=None, **kwargs):
        pushed_at.append(clock[0])
        return Result(host=task.host, changed=True, result="")

    monkeypatch.setattr("cnaas_nms.devicehandler.interface_state.napalm_configure", fake_napalm_configure)
    monkeypatch.setattr("time.sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))

    result = make_nornir().run(task=bounce_task, interfaces=["Ethernet1"], interval=20)

    assert not result["sw1"].failed
    assert pushed_at == [0, 20]


def test_a_bounce_names_the_interface_it_was_asked_to_bounce(template_repo, bounce):
    # Every interface in the request has to reach the device, otherwise a
    # multi-interface bounce silently leaves some of them alone.
    _, pushed = bounce(["Ethernet1", "Ethernet2"])

    assert all("Ethernet1,Ethernet2" in config for config in pushed)


def test_a_refusal_names_the_template_and_platform_the_operator_has_to_fix(template_repo, bounce_device):
    # The operator fixes this in the template repository, so what comes back
    # out of bounce_interfaces has to say which file for which platform, not
    # just that some step of the bounce did not complete.
    (template_repo / BOUNCE_UP).write_text("")

    with pytest.raises(ValueError) as refusal:
        bounce_device(["Ethernet1"])

    assert BOUNCE_UP in str(refusal.value)
    assert "eos" in str(refusal.value)


def test_a_bounce_that_pushed_both_halves_reports_success(template_repo, bounce_device):
    assert bounce_device(["Ethernet1"]) is True


# What an EX4100 running Junos 24.4 actually answers, recorded on testcampus1.
BOUNCE_STARTED = "\nBounce operation on interface ge-0/0/16 started with interval 10 secs.\n"
POE_BOUNCE_STARTED = "\nPoE bounce request received for ge-0/0/16 with interval 5s\n"
NO_SUCH_INTERFACE = "\nPort bounce: IFD object ge-0/0/99 doesn't exist\n"
NO_POE_ON_INTERFACE = "\nPoE not supported on ge-0/0/99\n"


# "show poe interface" in XML as NAPALM hands it back, recorded from EX switches
# running Junos 24.4: an access point drawing power, a PoE port with nothing
# drawing power, and a port the switch has no PoE for.
POE_DELIVERING = """
<rpc-reply xmlns:junos="http://xml.juniper.net/junos/24.4R2-S4.10/junos">
    <poe>
        <interface-information-detail>
            <interface-name-detail>mge-0/0/0</interface-name-detail>
            <interface-enabled-detail>Enabled</interface-enabled-detail>
            <interface-status-detail>ON</interface-status-detail>
            <interface-status-detail-extra>4P Port delivering 4P IEEE SSPD</interface-status-detail-extra>
            <interface-power-detail>11.4W</interface-power-detail>
        </interface-information-detail>
    </poe>
</rpc-reply>
"""
POE_IDLE = POE_DELIVERING.replace(">ON<", ">OFF<").replace("4P Port delivering 4P IEEE SSPD", "Detection In Progress")
POE_NOT_SUPPORTED = """
<rpc-reply>
    <poe>
        <interface-information-detail>
            <error>
                <parse/>
                <source-daemon>chassisd</source-daemon>
                <message>error: PoE is not supported on interface ae0</message>
            </error>
        </interface-information-detail>
    </poe>
</rpc-reply>
"""


@pytest.fixture
def bounce_port(monkeypatch):
    """Bounce ge-0/0/23 on a switch whose command replies are scripted.

    Returns a callable taking the reply to each command in turn, None for a
    command the switch refuses, which runs the real task and returns the
    commands the switch received and the task result.
    """

    def fake_napalm_cli(task, commands, **kwargs):
        reply = replies[len(sent)]
        sent.append(commands[0])
        if reply is None:
            raise ConnectionError("Unable to run {} on {}".format(commands[0], task.host.name))
        return Result(host=task.host, result={commands[0]: reply})

    sent: list = []
    replies: list = []
    monkeypatch.setattr("cnaas_nms.devicehandler.interface_state.napalm_cli", fake_napalm_cli)

    def run(command_replies, ifname="ge-0/0/23", interval=20):
        replies.extend(command_replies)
        host = Host(name="junosaccess", platform="junos")
        inventory = Inventory(hosts=Hosts({"junosaccess": host}), groups=Groups(), defaults=Defaults())
        nornir = Nornir(inventory=inventory, runner=SerialRunner())
        result = nornir.run(task=junos_bounce_task, interfaces=[ifname], interval=interval)["junosaccess"]
        return sent, result

    return run


def test_a_port_powering_its_device_is_power_cycled(bounce_port):
    # Bouncing only the link would leave an access point running on PoE, while
    # the point of a bounce is to restart it.
    sent, result = bounce_port([POE_DELIVERING, POE_BOUNCE_STARTED])

    assert not result.failed
    assert sent[-1] == "request interface bounce poe ge-0/0/23 interval 20"


@pytest.mark.parametrize("poe_status", [POE_IDLE, POE_NOT_SUPPORTED, None])
def test_a_port_not_powering_a_device_has_its_link_bounced(bounce_port, poe_status):
    # The switch refuses a PoE bounce where there is no PoE, so a port without
    # a powered device, or on a switch that cannot say, still gets bounced.
    sent, result = bounce_port([poe_status, BOUNCE_STARTED])

    assert not result.failed
    assert sent[-1] == "request interface bounce ge-0/0/23 interval 20"


def test_without_an_interval_the_switch_uses_its_own_default(bounce_port):
    # The interval is optional, so leaving it out has to give a command the
    # switch accepts.
    sent, result = bounce_port([POE_IDLE, BOUNCE_STARTED], interval=None)

    assert not result.failed
    assert sent[-1] == "request interface bounce ge-0/0/23"


@pytest.mark.parametrize(
    "output",
    [
        NO_SUCH_INTERFACE,
        NO_POE_ON_INTERFACE,
        "",
        "PoE bounce request rejected: port ge-0/0/16 is down",
        "Bounce operation on interface ge-0/0/16 failed",
    ],
)
def test_a_refusal_is_not_mistaken_for_a_bounce(bounce_port, output):
    # Junos refuses in ordinary output rather than by failing, and its refusals
    # carry no marker word of their own, so anything short of a confirmation
    # has to count as "did not happen" - including a refusal phrased with the
    # same words the confirmation uses.
    _, result = bounce_port([POE_DELIVERING, output])

    assert result.failed


@pytest.mark.parametrize("ifname", ["ge-0/0/23 | match secret", "ge-0/0/23\nshow configuration", "ge-0/0/23;id"])
def test_a_name_that_appends_a_second_command_never_reaches_the_switch(bounce_port, ifname):
    # The interface name is interpolated into CLI commands, so a name that is
    # not an interface name is refused before anything is sent.
    sent, result = bounce_port([POE_DELIVERING, POE_BOUNCE_STARTED], ifname=ifname)

    assert result.failed
    assert sent == []
