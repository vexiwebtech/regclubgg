import os
import sys
import argparse


ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

os.environ["WORKER_MODE"] = "registration"

from clubgg_bot import main_task_worker, run_proxy_diagnostic


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="ClubGG registration worker")
    parser.add_argument("--diagnose-proxy", action="store_true", help="Launch ClubGG and verify proxy wiring without registration")
    parser.add_argument("--animator-id", default=None, help="Optional animator/task id to use for --diagnose-proxy")
    parser.add_argument("--diagnose-screens", action="store_true", help="Classify ClubGG screens live (no clicks); operator navigates manually")
    parser.add_argument("--replay-screen-tests", action="store_true", help="Run the offline screenshot classifier regression (no ClubGG needed)")
    parser.add_argument("--test-email", action="store_true", help="Stage B: live-test the migrated email-entry -> verification_code step only")
    parser.add_argument("--keep-session", action="store_true", help="With --test-email: do NOT reset the CEF session first (default resets for a fresh start)")
    parser.add_argument("--test-otp", action="store_true", help="Stage B: resume the OPEN ClubGG session at verification_code -> enter OTP -> confirm password_setup (leaves ClubGG open)")
    parser.add_argument("--test-passkey-click", action="store_true", help="CONTROLLED EXPERIMENT: on the open passkey screen, force ClubGG foreground and deliver ONE Use-password click (0.27,0.77); capture is diagnostic-only, not required. Leaves ClubGG open.")
    parser.add_argument("--test-password", action="store_true", help="Stage B: on the open 'Set Your Password' screen, type the EXISTING dashboard password into both fields by geometry (capture diagnostic-only). Fills+STOPS by default; add --submit to also press Next. Leaves ClubGG open.")
    parser.add_argument("--submit", action="store_true", help="With --test-password: also click this screen's Next after filling both fields")
    parser.add_argument("--test-password-cursor", action="store_true", help="MOVE-ONLY diagnostic: re-read live GetWindowRect, move mouse to the Password-field target, verify GetCursorPos==target (DPI/RDP mapping check). No click, no typing; leaves cursor on the box for visual confirmation.")
    parser.add_argument("--test-password-sweep", action="store_true", help="MOVE-ONLY sweep: step the cursor down x=0.50 through y=0.55..0.73 (live GetWindowRect each step), pause ~1s, log screen+WindowFromPoint. No click/type. Operator identifies which y is centered on the Password box.")
    parser.add_argument("--test-next-sweep", action="store_true", help="MOVE-ONLY sweep of the Next button band: cursor x=0.50 through y=0.80..0.96 (live GetWindowRect each step), pause ~1s, log screen+WindowFromPoint. No click/type/submit. Operator identifies which y is centered on Next.")
    parser.add_argument("--run-full", action="store_true", help="CONTINUOUS end-to-end registration on ONE fresh email (fast, so the signup token can't expire): Join->Email->Next->fresh OTP->Passkey Use-password->Password->Confirm->Next. Locked geometry; capture never gates. Leaves ClubGG open and reports the post-submit screen.")
    parser.add_argument("--test-complete-sweep", action="store_true", help="MOVE-ONLY geometry discovery for the Complete Sign Up screen (country selector, checkbox, Complete button). No click/type. Operator pins the positions.")
    parser.add_argument("--run-complete", action="store_true", help="Run the Complete Sign Up stage on the CURRENT open session: select the dashboard profile country, check T&Cs, click Complete, report the next screen. Live geometry; capture best-effort. Leaves ClubGG open.")
    parser.add_argument("--test-complete-button-sweep", action="store_true", help="MOVE-ONLY sweep of the Complete button band (x=0.50, y=0.70..0.85). No click/type. Operator pins the Complete button center.")
    parser.add_argument("--run-complete-country", action="store_true", help="Country step ONLY of Complete Sign Up: open dropdown, type the dashboard country, click the result, then STOP before checkbox/Complete so the operator can confirm the country is correct. Leaves ClubGG open.")
    parser.add_argument("--run-complete-finish", action="store_true", help="Finish Complete Sign Up assuming the country is ALREADY selected: check the T&Cs box and click Complete (skips country selection). Leaves ClubGG open; reports the next screen.")
    parser.add_argument("--run-complete-button", action="store_true", help="Click ONLY the Complete button (country + checkbox already done). Does NOT re-click the checkbox (which would uncheck it). Leaves ClubGG open; reports the next screen.")
    parser.add_argument("--test-profile-sweep", action="store_true", help="MOVE-ONLY verification of Profile Settings targets (nickname, country, avatar, confirm). No click/type/submit. Prints a [PROFILE_SWEEP] summary for operator confirmation.")
    parser.add_argument("--run-profile", action="store_true", help="Profile Settings: type the dashboard nickname + select the dashboard avatar, then STOP before Confirm (operator verifies). Country is fixed/untouched. Leaves ClubGG open.")
    parser.add_argument("--run-profile-submit", action="store_true", help="Profile Settings: nickname + avatar + click Confirm, then report the result. Leaves ClubGG open.")
    parser.add_argument("--change-nickname-sweep", action="store_true", help="MOVE-ONLY geometry check of the POST-registration Change-Nickname targets (Me tab, pencil, field, Save). No click/type/submit. Run on a FRESH account to pin CHANGE_NICK_* before --change-nickname-submit.")
    parser.add_argument("--change-nickname", action="store_true", help="Post-registration: navigate Me -> pencil -> Change Nickname, type the dashboard nickname, then STOP before Save (operator verifies). Leaves ClubGG open.")
    parser.add_argument("--change-nickname-submit", action="store_true", help="Post-registration: Change Nickname + click Save, read the p=4 verdict via MITM, retry on a taken name. Leaves ClubGG open.")
    parser.add_argument("--avatar-sweep", action="store_true", help="MOVE-ONLY geometry check of the POST-registration Change-Avatar targets (Me tab, avatar pencil, first tile, outer-scroll, Apply). No click/scroll. Run on the Me screen to pin CHANGE_AVATAR_PENCIL / AVATAR_* before --change-avatar-submit.")
    parser.add_argument("--change-avatar", action="store_true", help="Post-registration: navigate Me -> avatar pencil, wait for the GGPass web picker, then STOP (operator verifies). Leaves ClubGG open.")
    parser.add_argument("--change-avatar-submit", action="store_true", help="Post-registration: open the avatar picker, select a tile, outer-scroll, Apply; the MITM injects the dashboard avatarId; read the 204 verdict. Leaves ClubGG open.")
    parser.add_argument("--personalize", action="store_true", help="Post-registration PAID sequence on the current open account: dismiss promo + change nickname + change avatar + scrape/push player ID. Leaves ClubGG open.")
    args = parser.parse_args()
    if args.diagnose_proxy:
        result = run_proxy_diagnostic(animator_id=args.animator_id)
        sys.exit(0 if result.get("success") else 1)
    if args.replay_screen_tests:
        from screen_model import run_replay_tests, ensure_sample_dirs
        ensure_sample_dirs()
        result = run_replay_tests()
        sys.exit(0 if result.get("success") else 1)
    if args.diagnose_screens:
        from screen_model import run_screen_diagnostic
        result = run_screen_diagnostic()
        sys.exit(0 if result.get("success") else 1)
    if args.test_email:
        from interaction import run_email_migration_test
        result = run_email_migration_test(animator_id=args.animator_id,
                                          reset_session=not args.keep_session)
        sys.exit(0 if result.get("success") else 1)
    if args.test_otp:
        from interaction import run_otp_migration_test
        result = run_otp_migration_test(animator_id=args.animator_id)
        sys.exit(0 if result.get("success") else 1)
    if args.test_passkey_click:
        from interaction import run_passkey_click_experiment
        result = run_passkey_click_experiment(animator_id=args.animator_id)
        sys.exit(0 if result.get("success") else 1)
    if args.test_password_cursor:
        from interaction import run_password_cursor_diagnostic
        result = run_password_cursor_diagnostic(animator_id=args.animator_id)
        sys.exit(0 if result.get("success") else 1)
    if args.test_password_sweep:
        from interaction import run_password_sweep_diagnostic
        result = run_password_sweep_diagnostic(animator_id=args.animator_id)
        sys.exit(0 if result.get("success") else 1)
    if args.test_next_sweep:
        from interaction import run_password_next_sweep_diagnostic
        result = run_password_next_sweep_diagnostic(animator_id=args.animator_id)
        sys.exit(0 if result.get("success") else 1)
    if args.run_full:
        from interaction import run_full_registration_test
        result = run_full_registration_test(animator_id=args.animator_id)
        sys.exit(0 if result.get("success") else 1)
    if args.test_complete_sweep:
        from interaction import run_complete_signup_sweep_diagnostic
        result = run_complete_signup_sweep_diagnostic(animator_id=args.animator_id)
        sys.exit(0 if result.get("success") else 1)
    if args.run_complete:
        from interaction import run_complete_signup_stage
        result = run_complete_signup_stage(animator_id=args.animator_id)
        sys.exit(0 if result.get("success") else 1)
    if args.run_complete_country:
        from interaction import run_complete_signup_stage
        result = run_complete_signup_stage(animator_id=args.animator_id, stop_after_country=True)
        sys.exit(0 if result.get("success") else 1)
    if args.run_complete_finish:
        from interaction import run_complete_signup_stage
        result = run_complete_signup_stage(animator_id=args.animator_id, skip_country=True)
        sys.exit(0 if result.get("success") else 1)
    if args.run_complete_button:
        from interaction import run_complete_signup_stage
        result = run_complete_signup_stage(animator_id=args.animator_id, skip_country=True, skip_checkbox=True)
        sys.exit(0 if result.get("success") else 1)
    if args.test_profile_sweep:
        from interaction import run_profile_sweep_diagnostic
        result = run_profile_sweep_diagnostic(animator_id=args.animator_id)
        sys.exit(0 if result.get("success") else 1)
    if args.run_profile:
        from interaction import run_profile_settings_stage
        result = run_profile_settings_stage(animator_id=args.animator_id, submit=False)
        sys.exit(0 if result.get("success") else 1)
    if args.run_profile_submit:
        from interaction import run_profile_settings_stage
        result = run_profile_settings_stage(animator_id=args.animator_id, submit=True)
        sys.exit(0 if result.get("success") else 1)
    if args.change_nickname_sweep:
        from interaction import run_change_nickname_sweep
        result = run_change_nickname_sweep(animator_id=args.animator_id)
        sys.exit(0 if result.get("success") else 1)
    if args.change_nickname:
        from interaction import run_nickname_change_stage
        result = run_nickname_change_stage(animator_id=args.animator_id, submit=False)
        sys.exit(0 if result.get("success") else 1)
    if args.change_nickname_submit:
        from interaction import run_nickname_change_stage
        result = run_nickname_change_stage(animator_id=args.animator_id, submit=True)
        sys.exit(0 if result.get("success") else 1)
    if args.avatar_sweep:
        from interaction import run_avatar_change_sweep
        result = run_avatar_change_sweep(animator_id=args.animator_id)
        sys.exit(0 if result.get("success") else 1)
    if args.change_avatar:
        from interaction import run_avatar_change_stage
        result = run_avatar_change_stage(animator_id=args.animator_id, submit=False)
        sys.exit(0 if result.get("success") else 1)
    if args.change_avatar_submit:
        from interaction import run_avatar_change_stage
        result = run_avatar_change_stage(animator_id=args.animator_id, submit=True)
        sys.exit(0 if result.get("success") else 1)
    if args.personalize:
        from interaction import run_post_registration_personalization
        result = run_post_registration_personalization(animator_id=args.animator_id)
        sys.exit(0 if result.get("success") else 1)
    if args.test_complete_button_sweep:
        from interaction import run_complete_button_sweep_diagnostic
        result = run_complete_button_sweep_diagnostic(animator_id=args.animator_id)
        sys.exit(0 if result.get("success") else 1)
    if args.test_password:
        from interaction import run_password_migration_test
        result = run_password_migration_test(animator_id=args.animator_id, submit=args.submit)
        sys.exit(0 if result.get("success") else 1)
    main_task_worker()
