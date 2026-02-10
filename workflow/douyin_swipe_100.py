import time

from phone_pilot.script_api import ScriptContext, reset_home_screen, clear_background, restart_app_pkg, swipe, launch_from_home


def main(ctx: ScriptContext) -> None:
    reset_home = reset_home_screen(ctx, home_presses=2)
    print("step1:", reset_home)
    clear = clear_background(ctx)
    print("step2:", clear)
    # restart_app_pkg(ctx, "com.ss.android.ugc.aweme")
    launch_home = launch_from_home(ctx, "抖音")
    print("step3:", launch_home)
    time.sleep(2.0)
    for _ in range(100):
        s = swipe(ctx, x1_pct=0.5, y1_pct=0.8, x2_pct=0.5, y2_pct=0.2, duration_ms=320, wait_s=0.2)
        print("step4:", s)
        time.sleep(5.0)


if __name__ == "__main__":
    main(ScriptContext(device_serial=None, platform="harmony"))
