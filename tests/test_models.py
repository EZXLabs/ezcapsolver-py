"""Wire-format mapping for task and solution models."""

from __future__ import annotations

import dataclasses
import json

import pytest

import ezcapsolver.solutions
import ezcapsolver.tasks
from ezcapsolver import (
    AkamaiSBSDSolution,
    AkamaiWebSolution,
    AkamaiWebTask,
    Cloudflare5sSolution,
    Cloudflare5sTask,
    CloudflareJsdPage,
    CloudflareMainBody,
    CloudflareSolution,
    CloudflareStep,
    CloudflareTask,
    CloudflareTurnstileScript,
    CloudflareTurnstileTask,
    DataDomeSolution,
    DataDomeStep,
    DataDomeTask,
    FunCaptchaClassificationSolution,
    FunCaptchaClassificationTask,
    FunCaptchaTask,
    HCaptchaClassificationSolution,
    HCaptchaClassificationTask,
    HCaptchaSolution,
    HCaptchaTask,
    IncapsulaSolution,
    IncapsulaTask,
    PerimeterXSolution,
    ReCaptchaSolution,
    ReCaptchaV2ClassificationTask,
    ReCaptchaV2EnterpriseTask,
    ReCaptchaV2Task,
    ReCaptchaV3Task,
    ReClassificationSolution,
    SolutionDecodeError,
    TaskMode,
    TaskType,
    TlsForwardTask,
    TlsHttpMethod,
)


def akamai_task(**overrides) -> AkamaiWebTask:
    """Build a fully populated Akamai task, reused by several cases."""
    return AkamaiWebTask(
        page_url="https://example.com",
        v3_url="https://example.com/v3.js",
        ua="UA",
        lang="en",
        abck="abck-value",
        bmsz="bmsz-value",
        script_base64="c2NyaXB0",
        **overrides,
    )


class TestTaskWireMapping:
    def test_camel_case_is_the_default(self):
        assert akamai_task().to_dict()["pageUrl"] == "https://example.com"

    def test_explicit_names_beat_camel_case(self):
        # The uppercase URL in websiteURL and the underscore in script_base64 require explicit
        # wire names; camelCase conversion cannot produce them.
        wire = ReCaptchaV2Task(website_url="https://example.com", website_key="key").to_dict()
        assert "websiteURL" in wire
        assert "websiteUrl" not in wire
        assert "script_base64" in akamai_task().to_dict()

    def test_none_valued_optionals_are_omitted(self):
        wire = ReCaptchaV2Task(website_url="u", website_key="k").to_dict()
        assert set(wire) == {"websiteURL", "websiteKey", "isInvisible"}

    def test_present_optionals_are_kept(self):
        wire = ReCaptchaV2Task(website_url="u", website_key="k", s="s-value").to_dict()
        assert wire["s"] == "s-value"

    def test_v3_defaults_to_invisible(self):
        assert ReCaptchaV3Task(website_url="u", website_key="k").to_dict()["isInvisible"] is True

    def test_extra_fields_are_flattened(self):
        wire = FunCaptchaTask(
            website_url="u", website_key="k", extra={"customField": "v"}
        ).to_dict()
        assert wire["customField"] == "v"

    def test_extra_cannot_overwrite_a_modelled_field(self):
        # An accidental duplicate in pass-through data must not silently replace a modelled field.
        wire = ReCaptchaV2Task(
            website_url="real", website_key="k", extra={"websiteURL": "spoofed"}
        ).to_dict()
        assert wire["websiteURL"] == "real"

    def test_hcaptcha_rqdata_is_lower_case_unlike_cloudflares(self):
        # One letter apart, and getting it wrong raises nothing — the parameter is
        # just ignored. HCaptcha takes a string here and Cloudflare an object, so
        # the two are not interchangeable either.
        hcaptcha = HCaptchaTask(
            website_url="u", website_key="k", lang="en-US", invisible=False, rq_data="rq"
        ).to_dict()
        assert hcaptcha["rqdata"] == "rq"
        assert "rqData" not in hcaptcha

        cloudflare = Cloudflare5sTask(
            website_url="u", proxy="p", rq_data={"cType": "managed"}
        ).to_dict()
        assert cloudflare["rqData"] == {"cType": "managed"}
        assert "rqdata" not in cloudflare

    def test_required_booleans_are_sent_even_when_false(self):
        # For both of these false is a statement rather than an omission: leaving
        # one out lets the service apply its own default instead.
        hcaptcha = HCaptchaTask(
            website_url="u", website_key="k", lang="en-US", invisible=False
        ).to_dict()
        assert hcaptcha["invisible"] is False
        # An unset rqdata has no business appearing in the request.
        assert "rqdata" not in hcaptcha

        forward = TlsForwardTask(tls_type="chrome", proxy="p", url="u").to_dict()
        assert forward["body_raw"] is False

    def test_incapsula_optionals_are_omitted_when_unset(self):
        wire = IncapsulaTask(script="s", script_url="su", page_url="p", ua="UA").to_dict()
        assert "acceptLanguage" not in wire
        assert "pow" not in wire

        supplied = IncapsulaTask(
            script="s", script_url="su", page_url="p", ua="UA", accept_language="en-US", pow="w"
        ).to_dict()
        assert supplied["acceptLanguage"] == "en-US"
        assert supplied["pow"] == "w"

    def test_enums_serialise_as_their_wire_strings(self):
        assert DataDomeTask(html_b64="x", step=DataDomeStep.TWO).to_dict()["step"] == "2"
        task = TlsForwardTask(tls_type="chrome", proxy="p", method=TlsHttpMethod.POST, url="u")
        assert task.to_dict()["method"] == "POST"

    def test_snake_case_survives_when_the_api_uses_it(self):
        assert "tls_type" in TlsForwardTask(tls_type="chrome", proxy="p", url="u").to_dict()

    def test_datadome_steps_and_script_fields_use_snake_case(self):
        assert [step.value for step in DataDomeStep] == ["1", "2", "3"]
        wire = DataDomeTask(
            step=DataDomeStep.THREE,
            html_b64="PGh0bWw+",
            user_agent="Mozilla/5.0",
            external_js_hash="js-hash",
            external_js_base64="anM=",
        ).to_dict()
        assert wire == {
            "step": "3",
            "html_b64": "PGh0bWw+",
            "image": "",
            "user_agent": "Mozilla/5.0",
            "external_js_hash": "js-hash",
            "external_js_base64": "anM=",
        }

    def test_datadome_step_two_sends_only_the_hash(self):
        # Step two carries no page, so an unset html_b64 must stay off the wire.
        wire = DataDomeTask(step=DataDomeStep.TWO, hash="js-hash").to_dict()
        assert wire == {"step": "2", "image": "", "hash": "js-hash"}

    def test_cloudflare_steps_go_out_as_integers(self):
        # Unlike DataDome's, these steps are JSON numbers, and an unnamed one still goes out.
        assert [int(step) for step in CloudflareStep] == list(range(1, 12))
        assert json.dumps(CloudflareTask(step=CloudflareStep.UA_VERSION).to_dict()) == '{"step": 1}'
        assert CloudflareTask(step=12).to_dict() == {"step": 12}

    def test_a_standalone_turnstile_sends_action_and_cdata_even_when_empty(self):
        wire = CloudflareTask(
            step=CloudflareStep.TURNSTILE_SCRIPT,
            website_url="https://example.com/",
            turnstile_page="cGFnZQ==",
            first_flow_data_5s_turn_page_url="https://challenges.cloudflare.com/x",
            action="login",
            cdata="",
        ).to_dict()
        assert wire == {
            "step": 4,
            "websiteURL": "https://example.com/",
            "turnstile_page": "cGFnZQ==",
            "first_flow_data_5s_turnPageUrl": "https://challenges.cloudflare.com/x",
            "action": "login",
            "cdata": "",
        }

    def test_cloudflare_nested_models_keep_their_wire_names(self):
        main_body = CloudflareMainBody(
            payload="cGF5bG9hZA==",
            url="/cdn-cgi/challenge-platform/h/b/orchestrate/chl_page/v1",
            c_h="ch",
            c_upmd_tk="/?__cf_chl_tk=tk",
            concat_history_replace_state="https://example.com/?__cf_chl_rt_tk=rt",
        )
        script = CloudflareTurnstileScript(
            payload={"s": 4},
            second_flow_url="https://challenges.cloudflare.com/flow",
            turnstile_ch="ts-ch",
            encode_payload="enc",
        )
        jsd_page = CloudflareJsdPage(params_r="ray", script_text="c2NyaXB0")
        wire = CloudflareTask(
            step=CloudflareStep.TURNSTILE_FIRST_FLOW,
            main_body=main_body,
            turnstile_script=script,
            jsd_page=jsd_page,
            is_precursor=False,
        ).to_dict()
        assert wire["main_body"] == {
            "payload": "cGF5bG9hZA==",
            "url": "/cdn-cgi/challenge-platform/h/b/orchestrate/chl_page/v1",
            "cH": "ch",
            "cUPMDTk": "/?__cf_chl_tk=tk",
            "concat_historyReplaceState": "https://example.com/?__cf_chl_rt_tk=rt",
        }
        assert wire["turnstile_script"] == {
            "payload": {"s": 4},
            "second_flow_url": "https://challenges.cloudflare.com/flow",
            "TurnstilecH": "ts-ch",
            "encodePayload": "enc",
        }
        # t and api go out even unset: an empty t and a false api are what the page held.
        assert wire["jsd_page"] == {
            "params_r": "ray",
            "params_t": "",
            "params_api": False,
            "script_text": "c2NyaXB0",
        }
        assert wire["is_precursor"] is False

    def test_the_first_akamai_round_needs_no_cookies_or_script(self):
        # Round 0 runs before the site has issued _abck or bm_sz, and the contract
        # marks all three optional with an empty-string default. Requiring them
        # would make callers write "" by hand, and would diverge from the Rust SDK.
        wire = AkamaiWebTask(
            page_url="https://example.com", v3_url="https://example.com/v3.js", ua="UA", lang="en"
        ).to_dict()
        assert wire["abck"] == ""
        assert wire["bmsz"] == ""
        assert wire["script_base64"] == ""
        # index is always sent: the contract wants the field present and non-null,
        # and 0 is the correct value for round 0.
        assert wire["index"] == 0


class TestTaskMetadata:
    def test_a_task_knows_its_own_type_mode_and_solution(self):
        # task_type and solution_type let solve() handle all 24 types without separate
        # branches; mode only records what the service documents.
        task = ReCaptchaV2Task(website_url="u", website_key="k")
        assert task.task_type is TaskType.RECAPTCHA_V2_TASK_PROXYLESS
        assert task.mode is TaskMode.POLLING
        assert ReCaptchaV2ClassificationTask.mode is TaskMode.SYNC
        assert task.solution_type is ReCaptchaSolution

    def test_variants_reuse_the_base_fields_and_only_change_the_type(self):
        base = ReCaptchaV2Task(website_url="u", website_key="k")
        variant = ReCaptchaV2EnterpriseTask(website_url="u", website_key="k")
        assert base.to_dict() == variant.to_dict()
        assert variant.task_type is TaskType.RECAPTCHA_V2_ENTERPRISE_TASK_PROXYLESS

    @pytest.mark.parametrize(
        ("task", "model"),
        [
            (
                FunCaptchaClassificationTask(image="i", question="q"),
                FunCaptchaClassificationSolution,
            ),
            (HCaptchaClassificationTask(), HCaptchaClassificationSolution),
        ],
    )
    def test_unconfirmed_shapes_use_a_placeholder_model(self, task, model):
        # The two types whose shape is unconfirmed each get a placeholder model: a
        # type callers can annotate against, with no invented business fields.
        # Fields get added as each one is confirmed.
        assert task.solution_type is model
        raw = {"objects": [3], "angle": 137.5}
        assert model.from_dict(raw).extra == raw


class TestTaskRepr:
    def test_no_task_prints_its_proxy(self):
        # Proxy URLs usually carry a username and password, and task objects are exactly what
        # gets printed while debugging. Walking every task keeps a new one from forgetting.
        with_proxy = {
            model
            for model in vars(ezcapsolver.tasks).values()
            if isinstance(model, type)
            and dataclasses.is_dataclass(model)
            and any(field.name == "proxy" for field in dataclasses.fields(model))
        }
        assert {
            ReCaptchaV2Task,
            ReCaptchaV3Task,
            FunCaptchaTask,
            HCaptchaTask,
            Cloudflare5sTask,
            CloudflareTurnstileTask,
            IncapsulaTask,
            TlsForwardTask,
        } <= with_proxy
        for model in with_proxy:
            proxy = next(field for field in dataclasses.fields(model) if field.name == "proxy")
            assert proxy.repr is False, f"{model.__name__}.proxy shows up in repr()"

    def test_printing_a_task_hides_the_proxy_but_still_sends_it(self):
        proxy = "http://user:hunter2@proxy.example.com:8080"
        task = ReCaptchaV2Task(website_url="u", website_key="k", proxy=proxy)
        for rendered in (repr(task), str(task), f"{task}"):
            assert "hunter2" not in rendered
            assert "proxy.example.com" not in rendered
        assert task.to_dict()["proxy"] == proxy


class TestSolutionDecoding:
    def test_unknown_fields_land_in_extra(self):
        solution = ReCaptchaSolution.from_dict(
            {"gRecaptchaResponse": "token", "brandNewField": {"nested": 1}}
        )
        assert solution.token == "token"
        assert solution.extra == {"brandNewField": {"nested": 1}}

    def test_cloudflare_5s_keeps_every_part_of_the_browser_state(self):
        # The old implementation reduced this structure to a string, losing header and body.
        solution = Cloudflare5sSolution.from_dict(
            {
                "header": {"user-agent": "UA"},
                "cookies": {"cf_clearance": "abc"},
                "tlsVersion": "chrome149",
                "body": "<html/>",
                "sToken": "st",
            }
        )
        assert solution.header == {"user-agent": "UA"}
        assert solution.cookies == {"cf_clearance": "abc"}
        assert solution.body == "<html/>"
        assert solution.tls_version == "chrome149"

    def test_perimeterx_underscored_cookies_map_to_clean_names(self):
        solution = PerimeterXSolution.from_dict(
            {"_px3": "px3", "_pxvid": "vid", "_pxde": "de", "_pxhd": "hd"}
        )
        assert solution.px3 == "px3"
        assert solution.extra == {"_pxhd": "hd"}

    def test_optional_fields_may_be_absent(self):
        assert AkamaiSBSDSolution.from_dict({"payload": "p"}).bm_lso_time is None
        assert AkamaiWebSolution.from_dict({"payload": "p"}).encodedata == ""
        assert HCaptchaSolution.from_dict({"generated_pass_UUID": "u"}).ua is None

    def test_datadome_uses_one_model_for_every_step(self):
        step1 = DataDomeSolution.from_dict({"url": "https://challenge"})
        step2 = DataDomeSolution.from_dict({"status": True})
        step3 = DataDomeSolution.from_dict(
            {"kind": "slider", "url": "https://check", "body": "b", "submit_after_ms": 1500}
        )
        assert step1.url == "https://challenge"
        assert step1.status is None
        assert step2.status is True
        assert step3.kind == "slider"
        assert step3.submit_after_ms == 1500
        # Declared fields decode into attributes, not into extra.
        assert step3.extra == {}

    def test_cloudflare_uses_one_model_for_every_step(self):
        browser = CloudflareSolution.from_dict(
            {"user_agent": "UA", "sec_ch_ua": "ch-ua", "accept_language": "en-US"}
        )
        assert (browser.user_agent, browser.sec_ch_ua) == ("UA", "ch-ua")
        assert browser.now_version is None
        probes = CloudflareSolution.from_dict(
            {
                "payload": {"s": 5},
                "token_url": "https://t",
                "status_url": "https://s",
                "socket": True,
                "png_url": "https://p",
                "newField": 1,
            }
        )
        assert probes.payload == {"s": 5}
        assert (probes.token_url, probes.status_url, probes.png_url) == (
            "https://t",
            "https://s",
            "https://p",
        )
        assert probes.socket is True
        assert probes.extra == {"newField": 1}
        assert CloudflareSolution.from_dict({"turnPageUrl": "https://f"}).turn_page_url == (
            "https://f"
        )
        jsd = CloudflareSolution.from_dict({"finally_url": "https://j", "encodePayload": "e"})
        assert (jsd.finally_url, jsd.encode_payload) == ("https://j", "e")

    def test_the_turnstile_script_is_read_out_of_step_four(self):
        answer = CloudflareSolution.from_dict(
            {
                "payload": {"s": 4},
                "second_flow_url": "https://flow",
                "TurnstilecH": "ts-ch",
                "encodePayload": "enc",
            }
        )
        assert CloudflareTurnstileScript.from_solution(answer) == CloudflareTurnstileScript(
            payload={"s": 4},
            second_flow_url="https://flow",
            turnstile_ch="ts-ch",
            encode_payload="enc",
        )
        incomplete = CloudflareSolution.from_dict({"payload": {"s": 4}, "encodePayload": "enc"})
        with pytest.raises(SolutionDecodeError, match="second_flow_url, turnstile_ch") as excinfo:
            CloudflareTurnstileScript.from_solution(incomplete)
        assert excinfo.value.raw == {"payload": {"s": 4}, "encodePayload": "enc"}

    @pytest.mark.parametrize(
        "model", [getattr(ezcapsolver.solutions, name) for name in ezcapsolver.solutions.__all__]
    )
    def test_a_missing_or_null_field_decodes_to_its_default(self, model):
        # The service can reshape a solution without notice, so no field may fail decoding.
        nulls = {spec.wire: None for spec in model._specs() if not spec.is_extra}
        assert model.from_dict({}) == model()
        assert model.from_dict(nulls) == model()

    def test_a_renamed_field_still_reaches_the_caller(self):
        solution = IncapsulaSolution.from_dict({"status": 200, "sensor": "s"})
        assert solution.data == ""
        assert solution.extra == {"sensor": "s"}

    def test_a_non_object_solution_raises(self):
        with pytest.raises(SolutionDecodeError):
            ReCaptchaSolution.from_dict("a bare string")


class TestClassificationSolution:
    def test_multi_grid_result(self):
        solution = ReClassificationSolution.from_dict({"type": "multi", "objects": [0, 3, 7]})
        assert solution.type == "multi"
        assert solution.is_multi
        assert not solution.is_single
        assert solution.objects == [0, 3, 7]
        assert solution.has_object is False

    @pytest.mark.parametrize("has_object", [True, False])
    def test_single_image_result(self, has_object):
        solution = ReClassificationSolution.from_dict({"type": "single", "hasObject": has_object})
        assert solution.type == "single"
        assert solution.is_single
        assert not solution.is_multi
        assert solution.has_object is has_object
        assert solution.objects == []

    def test_fields_are_preserved_regardless_of_type(self):
        payload = {
            "type": "single",
            "hasObject": True,
            "objects": [1],
            "confidence": {"score": 0.9},
        }
        solution = ReClassificationSolution.from_dict(payload)
        assert solution.has_object is True
        assert solution.objects == [1]
        assert solution.extra == {"confidence": {"score": 0.9}}
        assert solution.to_dict() == payload

    def test_an_unknown_discriminant_is_kept_verbatim(self):
        # New server-side challenge types must not cause the SDK to fail decoding.
        payload = {"type": "brand-new", "whatever": 1}
        solution = ReClassificationSolution.from_dict(payload)
        assert solution.type == "brand-new"
        assert not solution.is_multi
        assert not solution.is_single
        assert solution.extra == {"whatever": 1}
        assert solution.to_dict() == {**payload, "hasObject": False, "objects": []}

    def test_a_missing_type_does_not_infer_the_result_kind(self):
        solution = ReClassificationSolution.from_dict({"objects": [2]})
        assert solution.type == ""
        assert not solution.is_multi
        assert not solution.is_single
        assert solution.objects == [2]
        assert solution.has_object is False

    def test_extra_cannot_overwrite_the_declared_fields(self):
        solution = ReClassificationSolution(
            type="single",
            has_object=False,
            objects=[],
            extra={"type": "multi", "hasObject": True, "objects": [1], "later": 42},
        )
        assert solution.to_dict() == {
            "type": "single",
            "hasObject": False,
            "objects": [],
            "later": 42,
        }

    def test_a_non_object_solution_carries_the_raw_value_on_error(self):
        with pytest.raises(SolutionDecodeError) as excinfo:
            ReClassificationSolution.from_dict([0, 3])
        assert excinfo.value.raw == [0, 3]
