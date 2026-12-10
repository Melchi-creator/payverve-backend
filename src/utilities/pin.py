"""Reading PINs from a request without losing a leading zero."""


def pin_digits(value, *_):
    """Return a PIN as a string of digits, keeping any leading zero.

    reqparse calls a type with (value, name, operator); only value is used.

    Used as the reqparse type for PIN arguments. It used to be int, which
    turned "0123" into 123: the length check then refused it as 3 digits, so
    no PIN could start with 0. A JSON string is kept as written. A JSON
    number is read as before (str(1234) == "1234"), so existing PINs and
    clients that send numbers are unaffected; a number simply cannot carry a
    leading zero, so clients must send the PIN as a string to use one.
    """
    if isinstance(value, bool):
        raise ValueError('pin must be digits')
    if isinstance(value, int):
        text = str(value)
    elif isinstance(value, str):
        text = value.strip()
    else:
        raise ValueError('pin must be digits')

    if not text.isdigit() or not text.isascii():
        raise ValueError('pin must be digits')
    return text
