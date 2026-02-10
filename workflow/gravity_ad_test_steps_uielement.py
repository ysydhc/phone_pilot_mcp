import time

from airtest.utils.logwraper import json
from phone_pilot.core.ui.chain import find_text as step_find_text
from phone_pilot.core.ui.chain import swipe_up as step_swipe_up
from phone_pilot.script_api import ScriptContext, chain

def main(ctx: ScriptContext) -> dict | None:
    pin = "1111"
    pk = "anonymous.sns.community.gravity"
    target_text = "チャレンジ"
    icon_personal = "@res:gravity_test_icon_personal"
    tab = "ディリータスク"
    ad = "広告"
    key_ad_item = "anchor"

    setup = (
        chain(ctx)
        .unlock_device(pin=pin)
        .clear_background()
        .restart_app_pkg(pk)
        .done()
    )
    action = (
        chain(ctx)
        .find_image(icon_personal, threshold=0.55)
        .tap()
        .find_text(r"re:^\d+(?:\.\d+)?K$")
        .tap()
        .find_text(tab, retry_interval_ms=1000, retry_attempts=5)
        .tap()
        .repeat(
            step_swipe_up(duration_ms=3000), 
            max=3, 
            block={
                step_find_text(ad, use_ocr=False)
            }
        )
        .save(key_ad_item)
        .right(target_text)
        .tap()
        .done()
    )
    result = {"setup": setup, "action": action}
    print(json.dumps(result, indent=2))
    return result


if __name__ == "__main__":
    main(ScriptContext(device_serial="98e516bf0922"))
