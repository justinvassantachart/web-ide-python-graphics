"""Introductory 2D graphics for Web IDE Python programs.

This module talks to the host IDE over the Web IDE host byte device
(``/dev/debugger-sh-host``) using framing v1 and the graphics service v2. It is a
small, documented, retained-object API: create shapes and text, get back stable
handles, move/update/delete them, read mouse and keyboard input, and pace
animation with ``pause``.

Typical use::

    from graphics import Canvas

    c = Canvas(400, 300, title="Demo")
    box = c.create_rectangle(50, 50, 150, 120, fill="skyblue", outline="navy", width=2)
    c.create_text(200, 20, "Hello", color="black", font_size=16, anchor="center")
    while c.is_open():
        event = c.get_event()
        if event is None:
            continue
        if event.type == "mouseclick":
            box.move(10, 0)
        elif event.type == "keydown" and event.key == "q":
            break

The module name ``graphics`` (and ``graphics.turtle``) is reserved by the
companion; a workspace file named ``graphics.py`` is shadowed by this package.
"""

import math
import re
from web_ide_transport import get_connection, TransportError, TransportClosed

__all__ = [
    "Canvas",
    "GraphicsObject",
    "Event",
    "GraphicsError",
    "GraphicsClosed",
]

# Mirrors src/model/color.ts so invalid colors raise in Python instead of being
# silently dropped by the host. Must stay a subset-or-equal of the host set.
_NAMED_COLORS = frozenset(
    """transparent currentcolor aliceblue antiquewhite aqua aquamarine azure beige
    bisque black blanchedalmond blue blueviolet brown burlywood cadetblue
    chartreuse chocolate coral cornflowerblue cornsilk crimson cyan darkblue
    darkcyan darkgoldenrod darkgray darkgreen darkgrey darkkhaki darkmagenta
    darkolivegreen darkorange darkorchid darkred darksalmon darkseagreen
    darkslateblue darkslategray darkslategrey darkturquoise darkviolet deeppink
    deepskyblue dimgray dimgrey dodgerblue firebrick floralwhite forestgreen
    fuchsia gainsboro ghostwhite gold goldenrod gray green greenyellow grey
    honeydew hotpink indianred indigo ivory khaki lavender lavenderblush lawngreen
    lemonchiffon lightblue lightcoral lightcyan lightgoldenrodyellow lightgray
    lightgreen lightgrey lightpink lightsalmon lightseagreen lightskyblue
    lightslategray lightslategrey lightsteelblue lightyellow lime limegreen linen
    magenta maroon mediumaquamarine mediumblue mediumorchid mediumpurple
    mediumseagreen mediumslateblue mediumspringgreen mediumturquoise
    mediumvioletred midnightblue mintcream mistyrose moccasin navajowhite navy
    oldlace olive olivedrab orange orangered orchid palegoldenrod palegreen
    paleturquoise palevioletred papayawhip peachpuff peru pink plum powderblue
    purple rebeccapurple red rosybrown royalblue saddlebrown salmon sandybrown
    seagreen seashell sienna silver skyblue slateblue slategray slategrey snow
    springgreen steelblue tan teal thistle tomato turquoise violet wheat white
    whitesmoke yellow yellowgreen""".split()
)
_HEX_RE = re.compile(r"^#(?:[0-9a-f]{3}|[0-9a-f]{4}|[0-9a-f]{6}|[0-9a-f]{8})$", re.I)
_RGB_RE = re.compile(
    r"^rgba?\(\s*\d{1,3}\s*,\s*\d{1,3}\s*,\s*\d{1,3}\s*(?:,\s*(?:0|1|0?\.\d+)\s*)?\)$",
    re.I,
)
_FONT_FAMILIES = frozenset(
    ["sans-serif", "serif", "monospace", "system-ui", "cursive", "fantasy"]
)
_ANCHORS = frozenset(["nw", "n", "ne", "w", "center", "e", "sw", "s", "se"])

# Client-side limits (mirror of the host; prevents silent drops).
_MAX_OBJECTS = 10000
_MAX_POINTS = 10000
_MAX_SCENE_POINTS = 100000
_MAX_SCENE_TEXT_LEN = 1048576
_MAX_TEXT_LEN = 4096
_MAX_CANVAS_DIM = 4096
_MAX_PAUSE_MS = 60000


class GraphicsError(Exception):
    """A graphics API misuse or a host-reported error."""

    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


class GraphicsClosed(GraphicsError):
    """The graphics device closed (program stopped or host ended the run)."""

    def __init__(self, message="graphics device closed"):
        super().__init__(message, code="closed")


def _is_color(value):
    if not isinstance(value, str):
        return False
    text = value.strip().lower()
    if not text or len(text) > 64:
        return False
    if text in _NAMED_COLORS or _HEX_RE.match(text):
        return True
    if _RGB_RE.match(text):
        parts = text[text.index("(") + 1 : text.rindex(")")].split(",")[:3]
        return all(0 <= int(p.strip()) <= 255 for p in parts)
    return False


def _color(value, field):
    """Validates an optional color; None means 'no paint'."""
    if value is None:
        return None
    if not _is_color(value):
        raise GraphicsError("%s is not an allowed color: %r" % (field, value))
    return value


def _num(value, field):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise GraphicsError("%s must be a number" % field)
    if not math.isfinite(value):
        raise GraphicsError("%s must be finite" % field)
    return value


def _nonneg(value, field):
    """Mirrors the host's non-negative check (e.g. stroke width)."""
    n = _num(value, field)
    if n < 0:
        raise GraphicsError("%s must be >= 0" % field)
    return n


def _positive(value, field):
    """Mirrors the host's strictly-positive check (e.g. font size)."""
    n = _num(value, field)
    if n <= 0:
        raise GraphicsError("%s must be > 0" % field)
    return n


def _text_len(text):
    # Count UTF-16 code units, matching the host's JS string-length limit
    # exactly, so a client-accepted string is never dropped by the host.
    return len(text.encode("utf-16-le")) // 2


def _points(value, field):
    pts = list(value)
    if len(pts) > _MAX_POINTS:
        raise GraphicsError("%s exceeds %d points" % (field, _MAX_POINTS))
    out = []
    for i, p in enumerate(pts):
        pair = list(p)
        if len(pair) != 2:
            raise GraphicsError("%s[%d] must be (x, y)" % (field, i))
        out.append([_num(pair[0], "%s[%d].x" % (field, i)), _num(pair[1], "%s[%d].y" % (field, i))])
    return out


class _Connection:
    """Graphics facade; the neutral singleton owns the shared byte device."""
    def __init__(self):
        try:
            self._service = get_connection().service("graphics", version=2)
        except TransportClosed as exc:
            raise GraphicsClosed(str(exc)) from exc
        except TransportError as exc:
            raise GraphicsError(str(exc), exc.code) from exc

    def close(self):
        self._service.close()

    def command(self, op, **fields):
        return self._call(False, op, fields)

    def request(self, op, **fields):
        return self._call(True, op, fields)

    def _call(self, request, op, fields):
        try:
            if request:
                return self._service.request(op, **fields)
            return self._service.command(op, **fields)
        except TransportClosed as exc:
            raise GraphicsClosed(str(exc)) from exc
        except TransportError as exc:
            raise GraphicsError(str(exc), exc.code) from exc


class Event:
    """A mouse or keyboard event delivered by :meth:`Canvas.get_event`."""

    def __init__(self, data):
        self.type = data.get("kind")
        self.kind = self.type
        self.x = data.get("x")
        self.y = data.get("y")
        self.button = data.get("button")
        self.key = data.get("key")
        self.text = data.get("text")
        self.keysym = self.key
        self.control_id = data.get("controlId")
        self.value = data.get("value")

    def __repr__(self):
        return "Event(%r, x=%r, y=%r, key=%r)" % (self.type, self.x, self.y, self.key)


class GraphicsObject:
    """A stable handle to one drawn object. Methods mutate the live scene."""

    def __init__(self, canvas, object_id, shape=None):
        self._canvas = canvas
        self.id = object_id
        self.shape = shape
        self._deleted = False

    def _check(self):
        if self._deleted or self.id not in self._canvas._live:
            raise GraphicsError("object %r has been deleted" % self.id)

    def move(self, dx, dy):
        self._check()
        self._canvas._command("move", id=self.id, dx=_num(dx, "dx"), dy=_num(dy, "dy"))
        return self

    def move_to(self, x, y):
        self._check()
        self._canvas._command("moveto", id=self.id, x=_num(x, "x"), y=_num(y, "y"))
        return self

    def set_fill(self, color):
        return self._update(fill=_color(color, "fill"))

    def set_outline(self, color):
        return self._update(outline=_color(color, "outline"))

    def set_color(self, color):
        """Sets the object's primary paint: the stroke for lines/polylines
        (which have no interior), the fill for every other shape and text."""
        if self.shape in ("line", "polyline"):
            return self._update(outline=_color(color, "color"))
        return self._update(fill=_color(color, "color"))

    def set_width(self, width):
        return self._update(width=_nonneg(width, "width"))

    def set_opacity(self, opacity):
        return self._update(opacity=_num(opacity, "opacity"))

    def set_text(self, text):
        if not isinstance(text, str):
            raise GraphicsError("text must be a string")
        if _text_len(text) > _MAX_TEXT_LEN:
            raise GraphicsError("text exceeds %d characters" % _MAX_TEXT_LEN)
        return self._update(text=text)

    def set_font_size(self, size):
        return self._update(font_size=_positive(size, "font_size"))

    def _update(self, **props):
        self._check()
        self._canvas._command("update", id=self.id, props=props)
        return self

    def set_visible(self, visible):
        self._check()
        self._canvas._command("visible", id=self.id, on=bool(visible))
        return self

    def hide(self):
        return self.set_visible(False)

    def show(self):
        return self.set_visible(True)

    def to_front(self):
        return self._order("front")

    def to_back(self):
        return self._order("back")

    def forward(self):
        return self._order("forward")

    def backward(self):
        return self._order("backward")

    def _order(self, mode):
        self._check()
        self._canvas._command("order", id=self.id, mode=mode)
        return self

    def get_bounds(self):
        """Returns the object's measured bounds as a dict {x, y, w, h}."""
        self._check()
        return self._canvas._bounds(self.id)

    def delete(self):
        if self._deleted:
            return
        self._deleted = True
        self._canvas._delete(self.id)


class Canvas:
    """A drawing surface. Create one per program."""

    def __init__(self, width=300, height=200, title="", background="white"):
        global _ACTIVE_CANVAS
        if _ACTIVE_CANVAS is not None:
            raise GraphicsError("only one Canvas is supported per program")
        self._conn = _Connection()
        self._conn.request("init", client="python-graphics", version=2)
        self._next = 1
        self._live = set()
        self._resources = {}
        self._handles = {}
        self._images = {}
        self._controls = {}
        self._callbacks = {}
        self._text_ids = set()
        self._point_count = 0
        self._text_length = 0
        self._closed = False
        w = int(min(max(_num(width, "width"), 1), _MAX_CANVAS_DIM))
        h = int(min(max(_num(height, "height"), 1), _MAX_CANVAS_DIM))
        if not isinstance(title, str):
            raise GraphicsError("title must be a string")
        self._conn.command("canvas", w=w, h=h, title=title, background=_color(background, "background") or "white")
        metrics = self._conn.request("metrics")
        self.width = metrics.get("w", w)
        self.height = metrics.get("h", h)
        _ACTIVE_CANVAS = self

    # ---- drawing ----------------------------------------------------------

    def create_line(self, x1, y1, x2, y2, color="black", width=1, *, fill=None):
        if fill is not None:
            color = fill
        return self._add(
            "line", x1=_num(x1, "x1"), y1=_num(y1, "y1"), x2=_num(x2, "x2"), y2=_num(y2, "y2"),
            outline=_color(color, "color"), width=_nonneg(width, "width"),
        )

    def create_polyline(self, points, color="black", width=1, fill=None):
        return self._add(
            "polyline", points=_points(points, "points"),
            outline=_color(color, "color"), width=_nonneg(width, "width"), fill=_color(fill, "fill"),
        )

    def create_rectangle(self, x1, y1, x2, y2, fill=None, outline="black", width=1):
        x, y, w, h = _corners_to_box(x1, y1, x2, y2)
        return self._add(
            "rect", x=x, y=y, w=w, h=h,
            fill=_color(fill, "fill"), outline=_color(outline, "outline"), width=_nonneg(width, "width"),
        )

    def create_oval(self, x1, y1, x2, y2, fill=None, outline="black", width=1):
        x, y, w, h = _corners_to_box(x1, y1, x2, y2)
        return self._add(
            "oval", x=x, y=y, w=w, h=h,
            fill=_color(fill, "fill"), outline=_color(outline, "outline"), width=_nonneg(width, "width"),
        )

    def create_circle(self, cx, cy, radius, fill=None, outline="black", width=1):
        r = _num(radius, "radius")
        return self.create_oval(cx - r, cy - r, cx + r, cy + r, fill=fill, outline=outline, width=width)

    def create_polygon(self, points, fill=None, outline="black", width=1):
        return self._add(
            "polygon", points=_points(points, "points"),
            fill=_color(fill, "fill"), outline=_color(outline, "outline"), width=_nonneg(width, "width"),
        )

    def create_text(self, x, y, text, color="black", font_size=16, anchor="nw", font_family="sans-serif", *, fill=None):
        if fill is not None:
            color = fill
        if not isinstance(text, str):
            raise GraphicsError("text must be a string")
        if _text_len(text) > _MAX_TEXT_LEN:
            raise GraphicsError("text exceeds %d characters" % _MAX_TEXT_LEN)
        if anchor not in _ANCHORS:
            raise GraphicsError("anchor must be one of %s" % ", ".join(sorted(_ANCHORS)))
        if font_family not in _FONT_FAMILIES:
            raise GraphicsError("font_family must be one of %s" % ", ".join(sorted(_FONT_FAMILIES)))
        return self._add(
            "text", x=_num(x, "x"), y=_num(y, "y"), text=text,
            fill=_color(color, "color"), font_size=_positive(font_size, "font_size"),
            anchor=anchor, font_family=font_family,
        )

    def create_image(self, x, y, filename, *, width=None, height=None, sampling="smooth"):
        from .image import Image
        image = filename if isinstance(filename, Image) else Image(filename)
        if sampling not in ("smooth", "nearest"):
            raise GraphicsError("sampling must be smooth or nearest")
        resource = image._upload()
        obj = self._add("image", x=_num(x, "x"), y=_num(y, "y"),
                        w=_positive(image.width if width is None else width, "width"),
                        h=_positive(image.height if height is None else height, "height"),
                        resourceId=resource["resourceId"], resourceVersion=resource["version"], sampling=sampling)
        self._images[obj.id] = image
        return obj

    def create_image_with_size(self, x, y, width, height, filename):
        return self.create_image(x, y, filename, width=width, height=height)

    def set_image(self, obj, image):
        from .image import Image
        obj = _as_object(self, obj)
        if obj.shape != "image" or not isinstance(image, Image):
            raise GraphicsError("set_image expects an image object and Image")
        resource = image._upload()
        obj._update(resourceId=resource["resourceId"], resourceVersion=resource["version"])
        self._images[obj.id] = image
        image._release_previous()
        return obj

    def _add(self, shape, **fields):
        self._ensure_open()
        if len(self._live) >= _MAX_OBJECTS:
            raise GraphicsError("too many objects (max %d)" % _MAX_OBJECTS, code="too_many_objects")
        point_count = len(fields.get("points", []))
        text_length = _text_len(fields.get("text", ""))
        self._check_budget(point_count, text_length)
        object_id = "g%d" % self._next
        self._next += 1
        self._conn.command("add", id=object_id, shape=shape, **fields)
        self._live.add(object_id)
        self._resources[object_id] = (point_count, text_length)
        if shape == "text":
            self._text_ids.add(object_id)
        self._point_count += point_count
        self._text_length += text_length
        handle = GraphicsObject(self, object_id, shape)
        self._handles[object_id] = handle
        return handle

    # ---- scene control ----------------------------------------------------

    def clear(self):
        self._ensure_open()
        self._live.clear()
        self._handles.clear()
        self._images.clear()
        self._resources.clear()
        self._text_ids.clear()
        self._point_count = 0
        self._text_length = 0
        self._conn.command("clear")

    def move(self, obj, dx, dy):
        _as_object(self, obj).move(dx, dy)

    def delete(self, obj):
        _as_object(self, obj).delete()

    def _delete(self, object_id):
        self._live.discard(object_id)
        self._handles.pop(object_id, None)
        self._images.pop(object_id, None)
        points, text = self._resources.pop(object_id, (0, 0))
        self._text_ids.discard(object_id)
        self._point_count -= points
        self._text_length -= text
        self._conn.command("delete", id=object_id)

    def _command(self, op, id, **fields):
        self._ensure_open()
        if id not in self._live:
            raise GraphicsError("unknown object %r" % id, code="unknown_object")
        points, text = self._resources.get(id, (0, 0))
        new_text = _text_len(fields["props"]["text"]) if op == "update" and id in self._text_ids and "text" in fields.get("props", {}) else text
        self._check_budget(0, new_text - text)
        self._conn.command(op, id=id, **fields)
        self._resources[id] = (points, new_text)
        self._text_length += new_text - text

    def _check_budget(self, points, text):
        if self._point_count + points > _MAX_SCENE_POINTS or self._text_length + text > _MAX_SCENE_TEXT_LEN:
            raise GraphicsError("scene aggregate geometry or text limit exceeded", "limit_exceeded")

    def _bounds(self, object_id):
        self._ensure_open()
        if object_id not in self._live:
            raise GraphicsError("unknown object %r" % object_id, code="unknown_object")
        try:
            return self._conn.request("bounds", target=object_id)
        except GraphicsClosed:
            self._closed = True
            raise

    # ---- input / timing ---------------------------------------------------

    def get_event(self, timeout=None):
        """Blocks for the next input event, or returns None on timeout/close."""
        self._ensure_open()
        if timeout is not None and (isinstance(timeout, bool) or not isinstance(timeout, (int, float))):
            raise GraphicsError("timeout must be a number of seconds or None")
        try:
            # An unbounded wait is repeated bounded polling. It preserves the
            # public blocking API without disabling the host transport watchdog.
            timeout_ms = _MAX_PAUSE_MS if timeout is None else int(min(max(_num(timeout, "timeout"), 0), _MAX_PAUSE_MS / 1000) * 1000)
            while True:
                result = self._conn.request("wait_event", timeout_ms=timeout_ms)
                if timeout is not None or result.get("event"):
                    break
        except GraphicsClosed:
            self._closed = True
            return None
        data = result.get("event")
        return Event(data) if data else None

    def poll_event(self):
        """Returns the next queued event without blocking, or None."""
        self._ensure_open()
        try:
            result = self._conn.request("poll_event")
        except GraphicsClosed:
            self._closed = True
            return None
        data = result.get("event")
        return Event(data) if data else None

    def get_mouse(self):
        """Blocks until the next mouse click; returns (x, y) or None if closed.

        Only a click made after this call counts. The host queues input while
        the program is busy (computing, reading ``input()``, or stopped in the
        debugger) so polling loops never miss an event; a blocking wait must
        not be satisfied by one of those earlier clicks, so they are discarded
        first. Use :meth:`get_new_mouse_clicks` to read clicks already made.
        """
        if self.is_open():
            try:
                self._drain(["mouseclick"])
            except GraphicsClosed:
                self._closed = True
        while self.is_open():
            event = self.get_event()
            if event is None:
                continue
            if event.type == "mouseclick":
                return (event.x, event.y)
        return None

    def wait_for_click(self):
        """Blocks until the user clicks after this call; see :meth:`get_mouse`."""
        return self.get_mouse()

    def pause(self, milliseconds):
        """Host-timed, cancellable pause used to pace animation."""
        self._ensure_open()
        try:
            self._conn.request("pause", ms=int(min(max(_num(milliseconds, "milliseconds"), 0), _MAX_PAUSE_MS)))
        except GraphicsClosed:
            self._closed = True

    def get_width(self, obj=None):
        return self.width if obj is None else _as_object(self, obj).get_bounds()["w"]

    def get_height(self, obj=None):
        return self.height if obj is None else _as_object(self, obj).get_bounds()["h"]

    def get_left_x(self, obj):
        return _as_object(self, obj).get_bounds()["x"]

    def get_top_y(self, obj):
        return _as_object(self, obj).get_bounds()["y"]

    def moveto(self, obj, x, y):
        return _as_object(self, obj).move_to(x, y)

    def set_color(self, obj, color):
        return _as_object(self, obj).set_color(color)

    def set_fill_color(self, obj, color):
        return _as_object(self, obj).set_fill(color)

    def set_outline_color(self, obj, color):
        return _as_object(self, obj).set_outline(color)

    def set_hidden(self, obj, hidden):
        return _as_object(self, obj).set_visible(not hidden)

    def set_text(self, obj, text):
        return _as_object(self, obj).set_text(text)

    def get_text(self, obj):
        obj = _as_object(self, obj)
        obj._check()
        return self._conn.request("object", target=obj.id).get("text", "")

    def set_font(self, obj, font, size=None):
        obj = _as_object(self, obj)
        if font not in _FONT_FAMILIES:
            raise GraphicsError("font must be a supported generic font family")
        obj._update(font_family=font)
        if size is not None:
            obj.set_font_size(size)
        return obj

    def tag_raise(self, obj):
        return _as_object(self, obj).to_front()

    def tag_lower(self, obj):
        return _as_object(self, obj).to_back()

    def find_overlapping(self, x1, y1, x2, y2):
        result = self._conn.request("overlapping", x1=_num(x1, "x1"), y1=_num(y1, "y1"), x2=_num(x2, "x2"), y2=_num(y2, "y2"))
        return [self._handles[key] for key in result["ids"] if key in self._handles]

    def get_mouse_x(self):
        return self._conn.request("pointer")["x"]

    def get_mouse_y(self):
        return self._conn.request("pointer")["y"]

    def _drain(self, kinds):
        return [Event(event) for event in self._conn.request("drain_events", kinds=kinds)["events"]]

    def get_new_mouse_clicks(self):
        return self._drain(["mouseclick"])

    def get_new_key_presses(self):
        return self._drain(["keydown"])

    def get_new_button_clicks(self):
        return [event.control_id for event in self._drain(["controlclick"])]

    def _control(self, kind, label, value, callback=None, **fields):
        self._ensure_open()
        if not isinstance(label, str) or _text_len(label) > 256 or len(self._controls) >= 64:
            raise GraphicsError("control label or count exceeds limit")
        control_id = "c%d" % self._next
        self._next += 1
        self._conn.command("control_add", control=dict(id=control_id, kind=kind, label=label, value=value, **fields))
        self._controls[control_id] = kind
        if callback is not None:
            if not callable(callback):
                raise TypeError("callback must be callable")
            self._callbacks[control_id] = callback
        return control_id

    def create_text_field(self, label="Text", value="", callback=None):
        if not isinstance(value, str) or _text_len(value) > 4096:
            raise GraphicsError("text field value must be a string of at most 4096 characters")
        return self._control("text", label, value, callback)

    def create_button(self, label, callback=None):
        return self._control("button", label, "", callback)

    def create_checkbox(self, label, checked=False, callback=None):
        return self._control("checkbox", label, bool(checked), callback)

    def create_slider(self, label, minimum=0, maximum=100, value=20, callback=None):
        if any(type(n) is not int for n in (minimum, maximum, value)) or not -1000000 <= minimum <= value <= maximum <= 1000000:
            raise GraphicsError("slider requires bounded integer min/value/max")
        return self._control("slider", label, value, callback, min=minimum, max=maximum)

    def create_choice(self, label, options, value=None, callback=None):
        options = list(options)
        if not options or len(options) > 32 or any(not isinstance(option, str) or not option or len(option) > 128 for option in options) or len(set(options)) != len(options):
            raise GraphicsError("choice requires 1..32 distinct labels")
        value = options[0] if value is None else value
        if value not in options:
            raise GraphicsError("choice value must be one of its options")
        return self._control("choice", label, value, callback, options=options)

    def get_control_value(self, control):
        if control not in self._controls:
            raise GraphicsError("unknown control")
        return self._conn.request("control_value", target=control)["value"]

    get_text_field_text = get_control_value

    def set_control_value(self, control, value):
        if control not in self._controls:
            raise GraphicsError("unknown control")
        self._conn.command("control_set", id=control, value=value)

    def delete_control(self, control):
        if control in self._controls:
            self._conn.command("control_delete", id=control)
            self._controls.pop(control)
            self._callbacks.pop(control, None)

    delete_text_field = delete_control

    def dispatch_event(self, event):
        if event is not None and event.control_id in self._callbacks and event.type in ("controlsubmit", "controlclick", "controlchange"):
            self._callbacks[event.control_id](event)

    def update(self):
        self._ensure_open()
        self._conn.request("flush")

    def mainloop(self):
        self.update()
        while self.is_open():
            self.dispatch_event(self.get_event())

    def is_open(self):
        return not self._closed

    def _ensure_open(self):
        if self._closed:
            raise GraphicsClosed()

    def close(self):
        global _ACTIVE_CANVAS
        self._closed = True
        self._conn.close()
        if _ACTIVE_CANVAS is self:
            _ACTIVE_CANVAS = None


_ACTIVE_CANVAS = None


def _corners_to_box(x1, y1, x2, y2):
    ax, ay = _num(x1, "x1"), _num(y1, "y1")
    bx, by = _num(x2, "x2"), _num(y2, "y2")
    return min(ax, bx), min(ay, by), abs(bx - ax), abs(by - ay)


def _as_object(canvas, obj):
    if isinstance(obj, GraphicsObject):
        if obj._canvas is not canvas:
            raise GraphicsError("object belongs to another canvas")
        obj._check()
        return obj
    if isinstance(obj, str):
        if not 1 <= len(obj) <= 128:
            raise GraphicsError("object id must be 1..128 characters")
        if obj not in canvas._live:
            raise GraphicsError("unknown object %r" % obj)
        return canvas._handles[obj]
    raise GraphicsError("expected a graphics object or id")

# Image import is inert: decoding opens the existing neutral connection lazily.
from .image import Image, Pixel, SimpleImage, ImageError
__all__ += ["Image", "Pixel", "SimpleImage", "ImageError"]
