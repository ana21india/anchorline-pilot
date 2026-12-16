"""Gmail (or any IMAP/SMTP) mailbox: send reports, read incoming mail."""
import email
import hashlib
import imaplib
import os
import re
import smtplib
import ssl
from email.header import decode_header, make_header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, make_msgid, parseaddr


class Mailbox:
    def __init__(self):
        self.addr = os.environ.get("EMAIL_ADDRESS", "")
        self.password = os.environ.get("EMAIL_APP_PASSWORD", "")
        self.smtp_host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
        self.imap_host = os.environ.get("IMAP_HOST", "imap.gmail.com")
        if not self.addr or not self.password:
            raise RuntimeError("EMAIL_ADDRESS / EMAIL_APP_PASSWORD not set")

    def send(self, to, subject, text, html=None, in_reply_to=None, attachments=None):
        """attachments: list of (filename, bytes, mimetype)."""
        alt = MIMEMultipart("alternative")
        alt.attach(MIMEText(text, "plain", "utf-8"))
        if html:
            alt.attach(MIMEText(html, "html", "utf-8"))
        if attachments:
            from email.mime.base import MIMEBase
            from email import encoders
            msg = MIMEMultipart("mixed")
            msg.attach(alt)
            for fname, data, mime in attachments:
                main, _, sub_ = mime.partition("/")
                part = MIMEBase(main, sub_ or "octet-stream")
                part.set_payload(data)
                encoders.encode_base64(part)
                part.add_header("Content-Disposition", "attachment", filename=fname)
                msg.attach(part)
        else:
            msg = alt
        msg["From"] = formataddr(("Anchorline Pilot System", self.addr))
        msg["To"] = to
        msg["Subject"] = subject
        msg["Message-ID"] = make_msgid(domain=self.addr.split("@")[-1])
        if in_reply_to:
            msg["In-Reply-To"] = in_reply_to
            msg["References"] = in_reply_to
        with smtplib.SMTP_SSL(self.smtp_host, 465, context=ssl.create_default_context(), timeout=30) as s:
            s.login(self.addr, self.password)
            s.sendmail(self.addr, [to], msg.as_string())
        return msg["Message-ID"]

    def fetch_unseen(self, since_date="15-Dec-2026", limit=30):
        """Return unseen messages since a date WITHOUT marking them read (BODY.PEEK).
        The caller marks them read with mark_seen() only after processing succeeded."""
        out = []
        m = imaplib.IMAP4_SSL(self.imap_host, 993)
        try:
            m.login(self.addr, self.password)
            m.select("INBOX")
            typ, data = m.search(None, "UNSEEN", "SINCE", since_date)
            ids = (data[0].split() if data and data[0] else [])[-limit:]
            for i in ids:
                typ, msg_data = m.fetch(i, "(BODY.PEEK[])")
                if not msg_data or not msg_data[0]:
                    continue
                parsed = parse_message(email.message_from_bytes(msg_data[0][1]))
                parsed["imap_id"] = i.decode()
                out.append(parsed)
        finally:
            try:
                m.logout()
            except Exception:  # noqa: BLE001
                pass
        return out

    def mark_seen(self, imap_ids):
        if not imap_ids:
            return
        m = imaplib.IMAP4_SSL(self.imap_host, 993)
        try:
            m.login(self.addr, self.password)
            m.select("INBOX")
            for i in imap_ids:
                m.store(i, "+FLAGS", "\\Seen")
        finally:
            try:
                m.logout()
            except Exception:  # noqa: BLE001
                pass


def _dec(v):
    try:
        return str(make_header(decode_header(v or "")))
    except Exception:  # noqa: BLE001
        return v or ""


def parse_message(msg):
    name, addr = parseaddr(_dec(msg.get("From")))
    body = ""
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" and "attachment" not in str(part.get("Content-Disposition")):
                body = part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", "replace")
                break
        if not body:
            for part in msg.walk():
                if part.get_content_type() == "text/html":
                    raw = part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", "replace")
                    body = re.sub(r"<[^>]+>", " ", raw)
                    break
    else:
        body = msg.get_payload(decode=True).decode(msg.get_content_charset() or "utf-8", "replace")
    # strip quoted reply history
    # "On <date>, <name> <address> wrote:" may wrap onto a second or third line (no blank line inside the header)
    body = re.split(r"(?:^|\n)[ \t]*(?:On\s(?:(?!\n[ \t]*\n)[\s\S]){5,300}?wrote:|-{2,} ?Original Message)", body)[0]
    auth = " ".join(msg.get_all("Authentication-Results") or [])
    return {"message_id": msg.get("Message-ID") or "noid-" + hashlib.sha1(body.encode("utf-8", "replace")).hexdigest()[:16], "from_addr": addr.lower(),
            "from_name": name, "subject": _dec(msg.get("Subject")), "date": msg.get("Date"),
            "body": body.strip()[:6000], "auth": auth}


def auth_verdict(auth_header, from_addr):
    """'pass' if SPF or DKIM passed for the sender's domain, 'fail' if they failed, 'none' if unknown."""
    a = auth_header.lower()
    dom = from_addr.split("@")[-1].lower()
    if not a:
        return "none"
    if "dmarc=fail" in a:
        return "fail"
    if "dmarc=pass" in a:
        return "pass"
    if re.search(r"spf=fail|dkim=fail", a) and not re.search(r"dkim=pass|spf=pass", a):
        return "fail"
    if re.search(r"(dkim=pass[^;]*header\.(?:i|d)=@?[\w.-]*" + re.escape(dom) + ")|(spf=pass[^;]*" + re.escape(dom) + ")", a):
        return "pass"
    return "none"   # passes for some other domain do not count
