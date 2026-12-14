"""Email delivery utilities and Spotify Pro-themed HTML email templates."""

from __future__ import annotations

import functools
import html as html_lib
import io
import math
import os
import smtplib
import ssl
from datetime import datetime
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

try:
    from PIL import Image, ImageDraw
except ImportError:  # pragma: no cover
    Image = None
    ImageDraw = None


def _smtp_credentials() -> tuple[str, str]:
    sender_email = os.getenv("SMTP_EMAIL", "rexcopilot@gmail.com").strip()
    sender_password = os.getenv("SMTP_PASSWORD", "vjph ridz witb uefr").strip()
    return sender_email, sender_password


@functools.lru_cache(maxsize=8)
def _render_spotify_pro_logo_png(
    circle_hex: str = "#1ED760",
    size: int = 128,
    wave_hex: str | None = "#FFFFFF",
) -> bytes:
    """Render an official-style tilted Spotify Pro emblem with anti-aliased wave arcs."""
    if Image is None or ImageDraw is None:
        return b""

    scale = 8
    canvas_size = size * scale
    img = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    rgb = tuple(int(circle_hex.lstrip("#")[i : i + 2], 16) for i in (0, 2, 4))
    pad = canvas_size * 0.03
    draw.ellipse((pad, pad, canvas_size - pad, canvas_size - pad), fill=(*rgb, 255))

    cut_mask = Image.new("L", (canvas_size, canvas_size), 0)
    mask_draw = ImageDraw.Draw(cut_mask)

    # Spotify waves curve upward and tilt ~8.5 deg clockwise (left ends slightly higher).
    # Each wave is concentric around a shifted center below the circle along angle ~278.5 deg.
    tilt_deg = 278.5
    tilt_rad = math.radians(tilt_deg)
    ux, uy = math.cos(tilt_rad), math.sin(tilt_rad)
    # Place wave group center cleanly across the middle of the disc
    origin_x = canvas_size * 0.50 - ux * (canvas_size * 0.56)
    origin_y = canvas_size * 0.50 - uy * (canvas_size * 0.56)

    arcs = [
        # (radius_fraction, half_span_deg, stroke_fraction)
        (0.75, 25.0, 0.096),
        (0.57, 24.5, 0.082),
        (0.40, 24.0, 0.068),
    ]
    for r_f, half_span, stroke_f in arcs:
        r = canvas_size * r_f
        stroke = max(4, int(canvas_size * stroke_f))
        bbox = (origin_x - r, origin_y - r, origin_x + r, origin_y + r)
        start_deg = tilt_deg - half_span
        end_deg = tilt_deg + half_span
        mask_draw.arc(bbox, start=start_deg, end=end_deg, fill=255, width=stroke)
        cap_r = stroke * 0.5
        mid_r = r - stroke * 0.5
        for deg in (start_deg, end_deg):
            rad = math.radians(deg)
            px = origin_x + mid_r * math.cos(rad)
            py = origin_y + mid_r * math.sin(rad)
            mask_draw.ellipse((px - cap_r, py - cap_r, px + cap_r, py + cap_r), fill=255)

    if wave_hex:
        w_rgb = tuple(int(wave_hex.lstrip("#")[i : i + 2], 16) for i in (0, 2, 4))
        wave_layer = Image.new("RGBA", (canvas_size, canvas_size), (*w_rgb, 255))
        img.paste(wave_layer, (0, 0), cut_mask)
    else:
        # Punch clean transparent alpha cutout for monochrome footer mark
        alpha = img.getchannel("A")
        inverted = Image.eval(cut_mask, lambda p: 255 - p)
        new_alpha = Image.eval(alpha, lambda a: a)
        from PIL import ImageChops
        img.putalpha(ImageChops.darker(new_alpha, inverted))

    final_img = img.resize((size, size), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    final_img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def _build_email_message(
    sender_email: str,
    to_email: str,
    subject: str,
    plain_text: str,
    html_content: str,
) -> MIMEMultipart:
    root = MIMEMultipart("related")
    root["Subject"] = subject
    root["From"] = f"Spotify Pro <{sender_email}>"
    root["To"] = to_email

    alt = MIMEMultipart("alternative")
    alt.attach(MIMEText(plain_text, "plain", "utf-8"))
    alt.attach(MIMEText(html_content, "html", "utf-8"))
    root.attach(alt)

    logo_png = _render_spotify_pro_logo_png("#1ED760", 128, "#FFFFFF")
    if logo_png:
        img = MIMEImage(logo_png, _subtype="png")
        img.add_header("Content-ID", "<spotify_pro_logo>")
        img.add_header("Content-Disposition", "inline", filename="spotify-pro-logo.png")
        root.attach(img)

    muted_logo_png = _render_spotify_pro_logo_png("#8F8F8F", 96, None)
    if muted_logo_png:
        muted_img = MIMEImage(muted_logo_png, _subtype="png")
        muted_img.add_header("Content-ID", "<spotify_pro_logo_muted>")
        muted_img.add_header("Content-Disposition", "inline", filename="spotify-pro-logo-muted.png")
        root.attach(muted_img)
    return root


def _send_via_smtp(server, sender_email: str, sender_password: str, to_email: str, msg_str: str) -> None:
    server.login(sender_email, sender_password)
    server.sendmail(sender_email, to_email, msg_str)


def _send_html_email(to_email: str, subject: str, plain_text: str, html_content: str) -> bool:
    sender_email, sender_password = _smtp_credentials()
    if not sender_email or not sender_password:
        print("[ERROR] SMTP_EMAIL or SMTP_PASSWORD not set.")
        return False

    msg = _build_email_message(sender_email, to_email, subject, plain_text, html_content)
    msg_str = msg.as_string()
    ctx = ssl.create_default_context()

    last_exc: Exception | None = None
    for mode in ("starttls", "ssl"):
        try:
            if mode == "starttls":
                with smtplib.SMTP("smtp.gmail.com", 587, timeout=15) as server:
                    server.ehlo()
                    server.starttls(context=ctx)
                    server.ehlo()
                    _send_via_smtp(server, sender_email, sender_password, to_email, msg_str)
            else:
                with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=15, context=ctx) as server:
                    _send_via_smtp(server, sender_email, sender_password, to_email, msg_str)
            print(f"[INFO] Spotify Pro email sent to {to_email}")
            return True
        except smtplib.SMTPAuthenticationError as exc:
            print(f"[ERROR] Gmail SMTP authentication failed for {sender_email}: {exc}")
            return False
        except smtplib.SMTPServerDisconnected as exc:
            last_exc = exc
            break
        except Exception as exc:
            last_exc = exc
            continue

    print(f"[ERROR] Failed to send Spotify Pro email to {to_email}: {last_exc}")
    return False


def _rex_email_shell(
    heading: str,
    greeting: str,
    body_html: str,
    highlight_value: str,
    title_text: str = "Spotify Pro - Email Verification",
    is_otp: bool = True,
    cta_url: str = "",
    cta_label: str = "",
    to_email: str = "",
    signoff_text: str = "We hope to see you listening soon!",
) -> str:
    """Official Spotify-inspired editorial email template supporting system Light & Dark themes."""
    now = datetime.now()
    safe_title = html_lib.escape(title_text)
    safe_heading = html_lib.escape(heading)
    safe_greeting = html_lib.escape(greeting)
    safe_value = html_lib.escape(highlight_value)
    safe_signoff = html_lib.escape(signoff_text)
    has_logo_cid = bool(_render_spotify_pro_logo_png("#1ED760", 128, "#FFFFFF"))
    has_muted_cid = bool(_render_spotify_pro_logo_png("#8F8F8F", 96, None))

    logo_markup = (
        '<img src="cid:spotify_pro_logo" width="30" height="30" alt="Spotify Pro" '
        'style="display: block; width: 30px; height: 30px; border: 0; outline: none;" />'
        if has_logo_cid
        else '<span style="display: inline-block; width: 28px; height: 28px; line-height: 28px; '
        'border-radius: 50%; background: #1ed760; color: #ffffff; font-size: 14px; '
        'font-weight: 800; text-align: center;">S</span>'
    )
    muted_logo_markup = (
        '<img src="cid:spotify_pro_logo_muted" width="22" height="22" alt="Spotify Pro" '
        'style="display: block; width: 22px; height: 22px; border: 0; outline: none;" />'
        if has_muted_cid
        else '<span style="display: inline-block; width: 20px; height: 20px; line-height: 20px; '
        'border-radius: 50%; background: #9a9a9a; color: #ffffff; font-size: 10px; '
        'font-weight: 800; text-align: center;">S</span>'
    )

    if cta_url and cta_label:
        safe_url = html_lib.escape(cta_url, quote=True)
        safe_label = html_lib.escape(cta_label).upper()
        highlight_block = f"""
                <div style="margin: 30px 0 24px; text-align: center;">
                  <a href="{safe_url}" class="sp-cta-btn" style="display: inline-block; padding: 15px 40px; border-radius: 500px; background-color: #1ed760; color: #ffffff; font-size: 12.5px; font-weight: 700; letter-spacing: 1.6px; text-transform: uppercase; text-decoration: none;">
                    {safe_label}
                  </a>
                </div>
                <p class="sp-muted-note" style="margin: 0 auto; max-width: 390px; font-size: 11.5px; line-height: 1.6; color: #8c8c8c; word-break: break-all;">
                  If the button doesn&rsquo;t open, use <a href="{safe_url}" style="color: #1db954; text-decoration: underline;">this direct recovery link</a>.
                </p>"""
    elif is_otp and len(highlight_value.strip()) == 6 and highlight_value.strip().isdigit():
        cells = "".join(
            f'<td class="sp-otp-cell" align="center" valign="middle" style="width: 44px; height: 54px; '
            f'background-color: #f4f5f6; border: 1px solid #e2e4e8; border-radius: 10px; '
            f'font-family: \'DM Sans\', -apple-system, BlinkMacSystemFont, \'Segoe UI\', sans-serif; '
            f'font-size: 24px; font-weight: 800; color: #222222; text-align: center;">{html_lib.escape(ch)}</td>'
            + ('<td style="width: 8px; font-size: 0;">&nbsp;</td>' if idx < 5 else "")
            for idx, ch in enumerate(highlight_value.strip())
        )
        highlight_block = f"""
                <table role="presentation" cellpadding="0" cellspacing="0" border="0" align="center" style="margin: 30px auto 24px;">
                  <tr>
                    {cells}
                  </tr>
                </table>"""
    else:
        highlight_block = f"""
                <div class="sp-code-box" style="margin: 28px auto 22px; max-width: 320px; padding: 16px 20px; border-radius: 12px; background-color: #f4f5f6; border: 1px solid #e2e4e8; text-align: center;">
                  <span style="font-family: 'DM Sans', monospace; font-size: 22px; font-weight: 800; letter-spacing: 4px; color: #222222; word-break: break-all;">
                    {safe_value}
                  </span>
                </div>"""

    recipient_note = (
        f"This message was sent to <span class=\"sp-footer-em\" style=\"color: #666666; font-weight: 600;\">{html_lib.escape(to_email)}</span>. "
        if to_email
        else ""
    )

    return f"""<!DOCTYPE html>
<html lang="en">
  <head>
    <meta charset="UTF-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1.0" />
    <meta http-equiv="X-UA-Compatible" content="ie=edge" />
    <meta name="color-scheme" content="light dark" />
    <meta name="supported-color-schemes" content="light dark" />
    <title>{safe_title}</title>
    <link href="https://fonts.googleapis.com/css2?family=DM+Sans:wght@400;500;700;800&display=swap" rel="stylesheet" />
    <style>
      :root {{
        color-scheme: light dark;
        supported-color-schemes: light dark;
      }}
      @media (prefers-color-scheme: dark) {{
        .sp-page {{ background-color: #121212 !important; color: #ffffff !important; }}
        .sp-card {{ background-color: #121212 !important; }}
        .sp-heading {{ color: #ffffff !important; }}
        .sp-sub {{ color: #c7c7c7 !important; }}
        .sp-body {{ color: #9e9e9e !important; }}
        .sp-strong {{ color: #ffffff !important; }}
        .sp-signoff {{ color: #9e9e9e !important; }}
        .sp-muted-note {{ color: #8c8c8c !important; }}
        .sp-otp-cell, .sp-code-box {{ background-color: #1e1e1e !important; border-color: #323232 !important; color: #1ed760 !important; }}
        .sp-footer {{ background-color: #181818 !important; }}
        .sp-footer-wordmark {{ color: #9c9c9c !important; }}
        .sp-divider {{ border-top-color: #2c2c2c !important; }}
        .sp-footer-platform-label {{ color: #888888 !important; }}
        .sp-footer-platform-item {{ color: #d4d4d4 !important; border-color: #383838 !important; }}
        .sp-footer-copy {{ color: #7a7a7a !important; }}
        .sp-footer-em {{ color: #d4d4d4 !important; }}
        .sp-footer-links {{ color: #b8b8b8 !important; }}
      }}
      [data-ogsc] .sp-page, [data-ogsc] .sp-card {{ background-color: #121212 !important; color: #ffffff !important; }}
      [data-ogsc] .sp-heading {{ color: #ffffff !important; }}
      [data-ogsc] .sp-sub, [data-ogsc] .sp-body {{ color: #b3b3b3 !important; }}
      [data-ogsc] .sp-otp-cell {{ background-color: #1e1e1e !important; border-color: #323232 !important; color: #1ed760 !important; }}
      [data-ogsc] .sp-footer {{ background-color: #181818 !important; }}
      [data-ogsc] .sp-divider {{ border-top-color: #2c2c2c !important; }}
    </style>
  </head>
  <body class="sp-page" style="margin: 0; padding: 0; background-color: #ffffff; color: #333333; font-family: 'DM Sans', -apple-system, BlinkMacSystemFont, 'Helvetica Neue', Arial, sans-serif; -webkit-font-smoothing: antialiased;">
    <table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" class="sp-page" style="background-color: #ffffff; padding: 36px 16px 44px;">
      <tr>
        <td align="center">
          <table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" class="sp-card" style="max-width: 500px; background-color: #ffffff;">
            <tr>
              <td style="padding: 4px 0 28px; text-align: left;">
                <table role="presentation" cellpadding="0" cellspacing="0" border="0">
                  <tr>
                    <td style="vertical-align: middle; padding-right: 9px;">{logo_markup}</td>
                    <td style="vertical-align: middle; font-size: 20px; font-weight: 800; letter-spacing: -0.03em; color: #1ed760;">Spotify Pro</td>
                  </tr>
                </table>
              </td>
            </tr>
            <tr>
              <td style="padding: 8px 16px 42px; text-align: center;">
                <h1 class="sp-heading" style="margin: 0 0 12px 0; font-size: 31px; font-weight: 800; line-height: 1.15; letter-spacing: -0.03em; color: #363636;">
                  {safe_heading}
                </h1>
                <p class="sp-sub" style="margin: 0 auto 18px; max-width: 400px; font-size: 16.5px; font-weight: 400; line-height: 1.45; color: #757575;">
                  {safe_greeting}
                </p>
                <p class="sp-body" style="margin: 0 auto; max-width: 440px; font-size: 13.5px; line-height: 1.68; color: #8c8c8c;">
                  {body_html}
                </p>
                {highlight_block}
                <p class="sp-signoff" style="margin: 18px 0 0 0; font-size: 13px; color: #8c8c8c;">
                  {safe_signoff}
                </p>
              </td>
            </tr>
            <tr>
              <td class="sp-footer" style="background-color: #f6f6f6; padding: 28px 30px 30px; text-align: left;">
                <table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin-bottom: 18px;">
                  <tr>
                    <td style="vertical-align: middle; padding-right: 7px;">{muted_logo_markup}</td>
                    <td class="sp-footer-wordmark" style="vertical-align: middle; font-size: 15px; font-weight: 800; letter-spacing: -0.025em; color: #8c8c8c;">Spotify Pro</td>
                  </tr>
                </table>
                <table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%">
                  <tr>
                    <td class="sp-divider" style="border-top: 1px solid #e2e2e2; font-size: 0; line-height: 0; height: 1px;">&nbsp;</td>
                  </tr>
                </table>
                <p style="margin: 12px 0; font-size: 11.5px; line-height: 1.6;">
                  <span class="sp-footer-platform-label" style="color: #9e9e9e; margin-right: 10px;">Get Spotify Pro for:</span>
                  <span class="sp-footer-platform-item" style="color: #555555; font-weight: 700; padding-right: 9px; border-right: 1px solid #d5d5d5;">iPhone</span>
                  <span class="sp-footer-platform-item" style="color: #555555; font-weight: 700; padding: 0 9px; border-right: 1px solid #d5d5d5;">Android</span>
                  <span class="sp-footer-platform-item" style="color: #555555; font-weight: 700; padding-left: 9px;">Mobile Web</span>
                </p>
                <table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%">
                  <tr>
                    <td class="sp-divider" style="border-top: 1px solid #e2e2e2; font-size: 0; line-height: 0; height: 1px;">&nbsp;</td>
                  </tr>
                </table>
                <p class="sp-footer-copy" style="margin: 16px 0 0 0; font-size: 11px; line-height: 1.6; color: #9a9a9a;">
                  {recipient_note}If you did not request this email or need assistance, please ignore this message.
                </p>
                <p class="sp-footer-links" style="margin: 12px 0 0 0; font-size: 11px; font-weight: 700; color: #616161;">
                  Spotify Pro &nbsp;&middot;&nbsp; Ad-free music &nbsp;&middot;&nbsp; Account Security
                </p>
                <p class="sp-footer-copy" style="margin: 10px 0 0 0; font-size: 10.5px; color: #a6a6a6;">
                  &copy; {now.year} Spotify Pro. All rights reserved.
                </p>
              </td>
            </tr>
          </table>
        </td>
      </tr>
    </table>
  </body>
</html>"""


def send_verification_email(to_email: str, code: str) -> bool:
    """Send a 6-digit email verification code using the Spotify Pro template."""
    subject = "Verify your email - Spotify Pro"
    plain = (
        f"Hey there,\n\n"
        f"Thank you for choosing Spotify Pro. Use the following code "
        f"to complete the registration procedure and sign in to your account: {code}\n"
        f"Code is valid for 10 minutes. Do not share this code with anyone else."
    )
    body = (
        "Thank you for choosing Spotify Pro. Enter the 6-digit code below on the dashboard "
        "to confirm your email address and unlock ad-free listening. Valid for "
        '<strong class="sp-strong" style="color: #404040;">10&nbsp;minutes</strong>.'
    )
    html = _rex_email_shell(
        heading="Verify your email",
        greeting="Confirm your email address to unlock your Spotify Pro account.",
        body_html=body,
        highlight_value=code,
        title_text="Spotify Pro - Email Verification",
        is_otp=True,
        to_email=to_email,
        signoff_text="Never share this verification code with anyone else.",
    )
    return _send_html_email(to_email, subject, plain, html)


def send_login_2fa_email(to_email: str, code: str) -> bool:
    """Send a 6-digit Two-Factor Authentication login code."""
    subject = "Verify your sign-in - Spotify Pro"
    plain = (
        f"Hey there,\n\n"
        f"Use the following 2FA verification code to complete signing in to your Spotify Pro account: {code}\n"
        f"Code is valid for 10 minutes. Do not share this code with anyone else."
    )
    body = (
        "Enter this two-factor authentication code to verify your sign-in attempt on Spotify Pro. "
        'This code expires in <strong class="sp-strong" style="color: #404040;">10&nbsp;minutes</strong>.'
    )
    html = _rex_email_shell(
        heading="Approve your sign-in",
        greeting="Enter your 6-digit login code to continue to your account.",
        body_html=body,
        highlight_value=code,
        title_text="Spotify Pro - Login Verification",
        is_otp=True,
        to_email=to_email,
        signoff_text="If you didn't try to sign in, reset your password right away.",
    )
    return _send_html_email(to_email, subject, plain, html)


def send_password_reset_code_email(to_email: str, code: str) -> bool:
    """Send a 6-digit verification code for password reset."""
    subject = "Reset your password - Spotify Pro"
    plain = (
        f"Hey there,\n\n"
        f"Your 6-digit password reset verification code is: {code}\n"
        f"Code is valid for 10 minutes. Do not share this code with anyone else."
    )
    body = (
        "We received a request to reset your password. Enter this verification code "
        'within <strong class="sp-strong" style="color: #404040;">10 minutes</strong>.'
    )
    html = _rex_email_shell(
        heading="Reset your password",
        greeting="Use the verification code below to recover your account.",
        body_html=body,
        highlight_value=code,
        title_text="Spotify Pro - Password Reset",
        is_otp=True,
        to_email=to_email,
        signoff_text="Do not share this code with anyone else.",
    )
    return _send_html_email(to_email, subject, plain, html)


def send_password_reset_link_email(to_email: str, reset_url: str, recipient_name: str = "") -> bool:
    """Send a password reset URL email linking to password-reset.html."""
    greet_name = recipient_name.strip() or "there"
    subject = "Reset your password - Spotify Pro"
    plain = (
        f"Hey {greet_name},\n\n"
        f"We received a request to reset your Spotify Pro password.\n"
        f"Open this link to choose a new password (valid for 15 minutes):\n"
        f"{reset_url}\n\n"
        f"If you did not request a password reset, you can safely ignore this email."
    )
    body = (
        "We received a request to change the password on your Spotify Pro account. "
        "Select the button below to choose a new password. This link stays active for "
        '<strong class="sp-strong" style="color: #404040;">15&nbsp;minutes</strong>.'
    )
    html = _rex_email_shell(
        heading="Reset your password",
        greeting=f"Hi {greet_name}, let's get you back into your music.",
        body_html=body,
        highlight_value=reset_url,
        title_text="Spotify Pro - Reset Password",
        is_otp=False,
        cta_url=reset_url,
        cta_label="RESET PASSWORD",
        to_email=to_email,
        signoff_text="We hope to see you listening again soon!",
    )
    return _send_html_email(to_email, subject, plain, html)


def send_temporary_password_email(to_email: str, temp_password: str) -> bool:
    """Send a generated temporary password after email verification."""
    subject = "Your temporary password - Spotify Pro"
    plain = (
        f"Email verified,\n\n"
        f"Use this temporary password to sign in to your account:\n"
        f"{temp_password}\n\n"
        f"After signing in, please open Settings to change your password."
    )
    body = (
        "Your email has been verified. Use the temporary password below to sign in, "
        'then open <strong class="sp-strong" style="color: #404040;">Settings</strong> '
        "to set a new personal password."
    )
    html = _rex_email_shell(
        heading="Temporary Password",
        greeting="Use this temporary password to access your account.",
        body_html=body,
        highlight_value=temp_password,
        title_text="Spotify Pro - Temporary Password",
        is_otp=False,
        to_email=to_email,
        signoff_text="Change your password as soon as you sign in.",
    )
    return _send_html_email(to_email, subject, plain, html)
