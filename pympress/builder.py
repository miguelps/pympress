# -*- coding: utf-8 -*-
#
#       builder.py
#
#       Copyright 2017 Cimbali <me@cimba.li>
#
#       This program is free software; you can redistribute it and/or modify
#       it under the terms of the GNU General Public License as published by
#       the Free Software Foundation; either version 2 of the License, or
#       (at your option) any later version.
#
#       This program is distributed in the hope that it will be useful,
#       but WITHOUT ANY WARRANTY; without even the implied warranty of
#       MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#       GNU General Public License for more details.
#
#       You should have received a copy of the GNU General Public License
#       along with this program; if not, write to the Free Software
#       Foundation, Inc., 51 Franklin Street, Fifth Floor, Boston,
#       MA 02110-1301, USA.
"""
:mod:`pympress.ui_builder` -- abstract GUI management
-----------------------------------------------------

This module contains the tools to load the graphical user interface of pympress,
building the widgets/objects from XML (glade) files, applying translation "manually"
to avoid dealing with all the mess of C/GNU gettext's bad portability.
"""

import logging
logger = logging.getLogger(__name__)

import copy
from collections import deque

import gi
gi.require_version('Gtk', '3.0')
from gi.repository import Gtk, GObject, GLib, Gio

from pympress import util


class Builder(Gtk.Builder):
    """ GUI builder, inherits from :class:`~Gtk.Builder` to read XML descriptions of GUIs and load them.
    """
    #: `set` of :class:`~Gtk.Widget`s that have been built by the builder, and translated
    __built_widgets = set()

    #: `dict` mapping :class:`~Gtk.Paned` names to a `tuple` of (handler id of the size-allocate signal, remaining
    #: number of times we allow this signal to run), and we run the signal 2 * (depth + 1) for each pane.
    #: This is because size allocation is done bottom-up but each pane sets a top-down constraint.
    pending_pane_resizes = {}

    #: `dict` mapping vertical next+annotations :class:`~Gtk.Paned` to a `tuple` of (next widget, whether it is
    #: the first/top child): their handle is positioned so the next pane is exactly as tall as the slide(s)
    fit_paneds = {}
    #: `dict` mapping non-resizeable next+annotations `Gtk.Box`es to the next widget: the next pane gets
    #: its natural slide height and annotations expands to fill the rest
    fit_boxes = {}
    #: `list` of (widget, handler id) size-allocate handlers installed for fit panes, disconnected on rebuild
    _fit_next_handlers = []
    #: `set` of next-slide frames whose `vexpand` was disabled for a fit box (see _apply_fit_box),
    #: restored on rebuild
    _fit_box_frames = set()

    _glib_type_strings = {
        float: 'd',
        bool: 'b',
        int: 'x',
        str: 's',
    }

    _glib_type_getters = {
        'd': GLib.Variant.get_double,
        'b': GLib.Variant.get_boolean,
        'x': GLib.Variant.get_int64,
        's': GLib.Variant.get_string,
    }

    def __init__(self):
        super(Builder, self).__init__()


    @staticmethod
    def __translate_widget_strings(a_widget):
        """ Calls gettext on all strings we can find in a_widgets.

        Args:
            a_widget (:class:`~GObject.Object`): an object built by the builder, usually a widget
        """
        for str_prop in (prop.name for prop in a_widget.props if prop.value_type == GObject.TYPE_STRING):
            try:
                str_val = getattr(a_widget.props, str_prop)
                if str_val:
                    setattr(a_widget.props, str_prop, _(str_val))
            except TypeError:
                # Thrown when a string property is not readable
                pass

    @staticmethod
    def __recursive_translate_menu(menu):
        """ Calls gettext on all strings we can find in widgets, and recursively on its children.

        Args:
            menu (:class:`~Gio.Menu`): the menu to translate
        """
        menu_items = []
        for n in range(menu.get_n_items()):
            item = Gio.MenuItem.new_from_model(menu, n)

            label = item.get_attribute_value(Gio.MENU_ATTRIBUTE_LABEL, GLib.VariantType('s'))
            if label:
                item.set_label(_(label.get_string()))

            menu_items.append(item)

            link_iter = menu.iterate_item_links(n)
            while link_iter.next():
                Builder.__recursive_translate_menu(link_iter.get_value())

        menu.remove_all()
        for item in menu_items:
            menu.append_item(item)


    def get_callback_handler(self, handler_name):
        """ Returns the handler from its name, searching in target.

        Parse handler names and split on '.' to use recursion.

        Args:
            target (`object`): An object that has a method called `handler_name`
            handler_name (`str`): The name of the function to be connected to a signal

        Returns:
            `function`: A function bound to an object
        """
        target = self

        for attr in handler_name.split('.'):
            try:
                target = getattr(target, attr)
            except AttributeError:
                logger.error('Can not reach target of signal {}.{}()'.format(self, handler_name), exc_info=True)
                return None

        return target


    def signal_connector(self, builder, obj, signal_name, handler_name, connect_object, flags, *user_data):
        """ Callback for signal connection. Implements the `~Gtk.BuilderConnectFunc` function interface.

        Args:
            builder (:class:`~pympress.builder.Builder`): The builder, unused
            obj (:class:`~GObject.Object`): The object (usually a wiget) that has a signal to be connected
            signal_name (`str`): The name of the signal
            handler_name (`str`): The name of the function to be connected to the signal
            connect_object (:class:`~GObject.Object`): unused
            flags (:class:`~GObject.ConnectFlags`): unused
            user_data (`tuple`): supplementary positional arguments to be passed to the handler
        """
        try:
            handler = self.get_callback_handler(handler_name)
            obj.connect(signal_name, handler, *user_data)

        except Exception:
            logger.critical('Impossible to connect signal {} from object {} to handler {}'
                            .format(signal_name, obj, handler_name), exc_info = True)


    def connect_signals(self, base_target):
        """ Signal connector connecting to properties of `base_target`, or properties of its properties, etc.

        Args:
            base_target (:class:`~pympress.builder.Builder`): The target object, that has functions to be connected to
            signals loaded in this builder.
        """
        Builder.connect_signals_full(base_target, self.signal_connector)


    def load_ui(self, resource_name, **kwargs):
        """ Loads the UI defined in the file named resource_name using the builder.

        Args:
            resource_name (`str`): the basename of the glade file (without extension), identifying the resource to load.
        """
        self.add_from_file(util.get_ui_resource_file(resource_name, **kwargs))

        # Get all newly built objects
        new_objects = set(self.get_objects()) - self.__built_widgets
        self.__built_widgets.update(new_objects)

        for obj in new_objects:
            # pass new objects to manual translation
            if isinstance(obj, Gio.Menu):
                self.__recursive_translate_menu(obj)
            else:
                self.__translate_widget_strings(obj)

            # Instrospectively load objects. If we have a self.attr == None and this attr is the name of a built object,
            # link it together.
            if issubclass(type(obj), Gtk.Buildable):
                obj_id = Gtk.Buildable.get_name(obj)

                # set Gtk.Widget.name property to the value of the Gtk.Buildable id
                if issubclass(type(obj), Gtk.Widget):
                    Gtk.Widget.set_name(obj, obj_id)

                if hasattr(self, obj_id) and getattr(self, obj_id) is None:
                    setattr(self, obj_id, obj)


    def list_attributes(self, target):
        """ List the None-valued attributes of target.

        Args:
            target (`dict`): An object with None-valued attributes
        """
        for attr in dir(target):
            try:
                if attr[:2] + attr[-2:] != '____' and getattr(target, attr) is None:
                    yield attr
            except RuntimeError:
                pass


    def load_widgets(self, target):
        """ Fill in target with the missing elements introspectively.

        This means that all attributes of `target` that are None now must exist under the same name in the builder.

        Args:
            target (`dict`): An object with None-valued properties whose names correspond to ids of built widgets.
        """
        for attr in self.list_attributes(target):
            setattr(target, attr, self.get_object(attr))


    def replace_layout(self, layout, top_widget, leaf_widgets, pane_resize_handler=None):
        """ Remix the layout below top_widget with the layout configuration given in 'layout' (assumed to be valid!).

        Args:
            layout (`dict`): the json-parsed config string, thus a hierarchy of lists/dicts, with strings as leaves
            top_widget (:class:`~Gtk.Container`): The top-level widget under which we build the hierachyy
            leaf_widgets (`dict`): the map of valid leaf identifiers (strings) to the corresponding :class:`~Gtk.Widget`
            pane_resize_handler (function): callback function to be called when the panes are resized

        Returns:
            `dict`: The mapping of the used :class:`~Gtk.Paned` widgets to their relative handle position (in 0..1).
        """
        # take apart the previous/default layout
        containers = []
        widgets = top_widget.get_children()
        i = 0
        while i < len(widgets):
            w = widgets[i]
            if w in self.placeable_widgets.values():
                pass
            elif issubclass(type(w), Gtk.Box) or issubclass(type(w), Gtk.Paned):
                widgets.extend(w.get_children())
                containers.append(w)
            w.get_parent().remove(w)
            i += 1

        # cleanup widgets
        del widgets[:]
        while containers:
            containers.pop().destroy()
        self.pending_pane_resizes.clear()

        # Reset next-slide fit panes (see fit_next_pane)
        for widget, handler_id in self._fit_next_handlers:
            try:
                widget.disconnect(handler_id)
            except Exception:
                pass
        self._fit_next_handlers = []
        self.fit_paneds = {}
        if self.fit_boxes and leaf_widgets and 'next' in leaf_widgets:
            # fit_next_box may have set an explicit height request on the next widget
            leaf_widgets['next'].set_size_request(-1, -1)
        for frame in self._fit_box_frames:
            try:
                frame.set_vexpand(True)
            except Exception:
                pass
        self._fit_box_frames = set()
        self.fit_boxes = {}

        # iterate over new layout to build it, using a BFS
        widgets_to_add = deque([(top_widget, copy.deepcopy(layout))])
        pane_resize = set()
        pane_handle_pos = {}

        while widgets_to_add:
            parent, w_desc = widgets_to_add.popleft()

            if type(w_desc) is str:
                w = leaf_widgets[w_desc]

            else:
                # get new container widget
                if 'resizeable' in w_desc and w_desc['resizeable']:
                    orientation = getattr(Gtk.Orientation, w_desc['orientation'].upper())
                    w = Gtk.Paned.new(orientation)
                    w.set_wide_handle(True)

                    # Vertical next+annotations stack: size the next pane to the slide(s) only,
                    # annotations gets the remaining height (see fit_next_pane)
                    child_names = [c for c in w_desc.get('children', []) if type(c) is str]
                    is_fit_pane = (orientation == Gtk.Orientation.VERTICAL and
                                   set(child_names) == {'next', 'annotations'})
                    if is_fit_pane:
                        next_widget = leaf_widgets['next']
                        self.fit_paneds[w] = (next_widget, child_names[0] == 'next')
                        self._connect_fit_handlers(w, next_widget, self.fit_next_pane)

                    # Add on resize events
                    if pane_resize_handler:
                        w.connect('notify::position', pane_resize_handler)
                        w.connect('button-release-event', pane_resize_handler)

                    # left pane is first child
                    widgets_to_add.append((w, w_desc['children'].pop()))

                    if 'proportions' in w_desc:
                        right_pane = w_desc['proportions'].pop()
                        left_pane  = w_desc['proportions'].pop()
                        w_desc['proportions'].append(left_pane + right_pane)

                        pane_handle_pos[w] = left_pane / (left_pane + right_pane)
                        pane_resize.add(w)
                    else:
                        pane_handle_pos[w] = 0.5

                    if is_fit_pane:
                        # fit_next_pane (connected above) positions the handle; don't let the
                        # configured proportions fight it
                        w.set_name('GtkPanedFit{}'.format(len(self.fit_paneds)))
                    else:
                        hid = w.connect('size-allocate', self.resize_paned, pane_handle_pos[w])

                        w.set_name('GtkPaned{}'.format(len(self.pending_pane_resizes)))
                        self.pending_pane_resizes[w.get_name()] = (hid, 2 * len(self.pending_pane_resizes) + 1)

                    # if more than 2 children are to be added, add the 2+ from the right side in a new child Gtk.Paned
                    widgets_to_add.append((w, w_desc['children'][0] if len(w_desc['children']) == 1 else w_desc))
                else:
                    w = Gtk.Box.new(getattr(Gtk.Orientation, w_desc['orientation'].upper()), 5)
                    w.set_spacing(10)

                    # Vertical next+annotations stack: next gets only the slide height,
                    # annotations expands (see packing below)
                    child_names = [c for c in w_desc.get('children', []) if type(c) is str]
                    if w.get_orientation() == Gtk.Orientation.VERTICAL and set(child_names) == {'next', 'annotations'}:
                        self.fit_boxes[w] = leaf_widgets['next']
                        w.set_homogeneous(False)
                        self._connect_fit_handlers(w, leaf_widgets['next'], self.fit_next_box)
                    else:
                        w.set_homogeneous(True)

                    widgets_to_add.extend((w, c) for c in w_desc['children'])

            if issubclass(type(parent), Gtk.Box):
                # In a fit box, only annotations expands; next keeps its natural slide height
                # (fill stays on so next still gets the full width)
                expand = parent not in self.fit_boxes or w is leaf_widgets.get('annotations')
                parent.pack_start(w, expand, True, 0)
            else:
                # it's a Gtk.Paned
                if parent.get_child2() is None:
                    parent.pack2(w, True, True)
                    if parent.get_orientation() == Gtk.Orientation.HORIZONTAL:
                        w.set_margin_start(8)
                    else:
                        w.set_margin_top(8)
                else:
                    parent.pack1(w, True, True)
                    if parent.get_orientation() == Gtk.Orientation.HORIZONTAL:
                        w.set_margin_end(8)
                    else:
                        w.set_margin_bottom(8)

        return pane_handle_pos


    def resize_paned(self, paned, rect, relpos):
        """ Resize `paned` to have its handle at `relpos`, then disconnect this signal handler.

        Called from the :func:`Gtk.Widget.signals.size_allocate` signal.

        Args:
            paned (:class:`~Gtk.Paned`): Panel whose size has just been allocated, and whose handle needs initial
                                         placement.
            rect (:class:`~Gdk.Rectangle`): The rectangle specifying the size that has just been allocated to `~paned`
            relpos (`float`): A number between `0.` and `1.` that specifies the handle position

        Returns:
            `True`
        """
        size = rect.width if paned.get_orientation() == Gtk.Orientation.HORIZONTAL else rect.height
        handle_pos = int(round(relpos * size))
        GLib.idle_add(paned.set_position, handle_pos)

        name = paned.get_name()
        handler_id, sizes = self.pending_pane_resizes[name]
        self.pending_pane_resizes[name] = (handler_id, sizes - 1)

        if sizes <= 0:
            paned.disconnect(handler_id)

        return True


    def _connect_fit_handlers(self, container, next_widget, handler):
        """ Connect the signals that can change the height the next slide(s) need to `handler`.

        `handler` is called with `container` whenever the next pane is resized, its content is
        rearranged (frames added/removed), or a slide frame's aspect ratio changes (page change) --
        none of which necessarily resize the container.

        Args:
            container (:class:`~Gtk.Paned` or :class:`~Gtk.Box`): The fit container to resize
            next_widget (:class:`~Gtk.Widget`): The next slide(s) widget
            handler (function): `fit_next_pane` or `fit_next_box`
        """
        container.connect('size-allocate', handler)

        handler_id = next_widget.connect('size-allocate', lambda _w, _a, c=container: handler(c))
        self._fit_next_handlers.append((next_widget, handler_id))

        if isinstance(next_widget, Gtk.Grid):
            for signal_name in ('add', 'remove'):
                handler_id = next_widget.connect(signal_name, lambda *_a, c=container: handler(c))
                self._fit_next_handlers.append((next_widget, handler_id))

            for child in next_widget.get_children():
                if isinstance(child, Gtk.AspectFrame):
                    handler_id = child.connect('notify::ratio', lambda *_a, c=container: handler(c))
                    self._fit_next_handlers.append((child, handler_id))


    @staticmethod
    def _aspect_frame_needed_height(frame, width):
        """ Height an :class:`~Gtk.AspectFrame` needs at `width` for its child to fill it at the frame ratio.

        An aspect frame's preferred height is unrelated to its ratio (it is just label + borders +
        the child's preferred height), so compute the slide height from the ratio and add the
        frame decoration overhead, measured as the preferred-height difference with its child.
        """
        ratio = frame.get_property('ratio')
        if ratio <= 0:
            return frame.get_preferred_height_for_width(width)[1]

        overhead = 0
        children = [c for c in frame.get_children() if c is not frame.get_label_widget()]
        if children:
            overhead = (frame.get_preferred_height_for_width(width)[1] -
                        children[0].get_preferred_height_for_width(width)[1])
            overhead = max(0, overhead)

        return int(round(width / ratio + overhead))


    def _slide_height_for_width(self, widget, width):
        """ Height the slide(s) in the next widget need at the given (allocated) width.

        Args:
            widget (:class:`~Gtk.Widget`): The next widget (a grid of aspect frames, or similar)
            width (`int`): Width allocated to the widget, including its margins

        Returns:
            `int`: Height needed for the slide(s), excluding the widget's own margins
        """
        available = width - widget.get_margin_left() - widget.get_margin_right()
        if available <= 0:
            return 0

        if isinstance(widget, Gtk.Grid):
            children = [c for c in widget.get_children() if c.get_visible()]
            if not children:
                return widget.get_preferred_height_for_width(available)[1]

            # The next widget is a homogeneous grid of slide frames: every column is
            # available / ncols wide, every row is a frame height at that width
            ncols = 0
            nrows = 0
            cells = []
            for child in children:
                left = widget.child_get_property(child, 'left-attach')
                top = widget.child_get_property(child, 'top-attach')
                span_w = widget.child_get_property(child, 'width')
                span_h = widget.child_get_property(child, 'height')
                ncols = max(ncols, left + span_w)
                nrows = max(nrows, top + span_h)
                cells.append((child, top, span_w, span_h))

            if ncols <= 0 or nrows <= 0:
                return widget.get_preferred_height_for_width(available)[1]

            col_spacing = widget.get_column_spacing()
            row_spacing = widget.get_row_spacing()
            column_width = (available - (ncols - 1) * col_spacing) / ncols

            row_heights = [0] * nrows
            for child, top, span_w, span_h in cells:
                cell_width = span_w * column_width + (span_w - 1) * col_spacing
                if isinstance(child, Gtk.AspectFrame):
                    needed = self._aspect_frame_needed_height(child, cell_width)
                else:
                    needed = child.get_preferred_height_for_width(cell_width)[1]

                for row in range(top, top + span_h):
                    row_heights[row] = max(row_heights[row], needed / span_h)

            return int(round(sum(row_heights) + (nrows - 1) * row_spacing))

        elif isinstance(widget, Gtk.AspectFrame):
            return self._aspect_frame_needed_height(widget, available)

        else:
            return widget.get_preferred_height_for_width(available)[1]


    @staticmethod
    def _paned_handle_size(paned):
        """ Current handle size of a vertical `Gtk.Paned`, derived from its children's allocations. """
        child1, child2 = paned.get_child1(), paned.get_child2()
        if child1 is None or child2 is None:
            return 0

        handle = (paned.get_allocated_height() -
                  child1.get_allocated_height() - child1.get_margin_top() - child1.get_margin_bottom() -
                  child2.get_allocated_height() - child2.get_margin_top() - child2.get_margin_bottom())

        # Sanity-clamp: a hidden child makes this useless (the leftover space is not handle)
        return handle if 0 <= handle <= 50 else 0


    def fit_next_pane(self, paned, *args):
        """ Position a vertical next+annotations paned so the next pane is exactly as tall as the slide(s).

        Called on size-allocate of the paned and of the next widget, when the next frames are
        rearranged, and when a slide's aspect ratio changes. The annotations pane then
        automatically gets all remaining height. Applying is deferred to idle so that transient
        states (e.g. frames being rearranged) don't flicker the handle.

        Args:
            paned (:class:`~Gtk.Paned`): The paned to position
        """
        if paned not in self.fit_paneds:
            return

        GLib.idle_add(self._apply_fit_pane, paned)


    def _apply_fit_pane(self, paned):
        """ Apply a pending next-pane fit for a paned (see `fit_next_pane`). """
        if paned not in self.fit_paneds:
            return False

        next_widget, next_is_first = self.fit_paneds[paned]
        width, height = paned.get_allocated_width(), paned.get_allocated_height()
        if width <= 0 or height <= 0:
            return False

        desired = self._slide_height_for_width(next_widget, width)
        margins = next_widget.get_margin_top() + next_widget.get_margin_bottom()

        if next_is_first:
            position = desired + margins
        else:
            position = height - self._paned_handle_size(paned) - desired - margins

        position = max(0, min(position, height))

        if paned.get_position() != position:
            paned.set_position(position)

        return False


    def fit_next_box(self, box, *args):
        """ Size the next pane in a vertical next+annotations box to exactly the slide(s) height.

        Sets an explicit height request on the next widget (cleared on the next layout rebuild);
        annotations expands to fill all remaining height. The request is applied on idle: setting
        it from a size-allocate handler would be lost before the next allocation pass.

        Args:
            box (:class:`~Gtk.Box`): The box to resize
        """
        if box not in self.fit_boxes:
            return

        GLib.idle_add(self._apply_fit_box, box)


    def _apply_fit_box(self, box):
        """ Apply a pending next-pane fit for a box (see `fit_next_box`). """
        if box not in self.fit_boxes:
            return False

        next_widget = self.fit_boxes[box]
        width = box.get_allocated_width()
        if width <= 0:
            return False

        # A vexpand-ing frame inside the next grid makes the box split the extra height with it
        # regardless of packing; disable vexpand on the frames so the box honours the request below
        if isinstance(next_widget, Gtk.Grid):
            for child in next_widget.get_children():
                if child.get_vexpand():
                    child.set_vexpand(False)
                    self._fit_box_frames.add(child)

        desired = self._slide_height_for_width(next_widget, width)

        if next_widget.get_size_request()[1] != desired:
            next_widget.set_size_request(-1, desired)

        return False


    @staticmethod
    def setup_actions(actions, action_map=None):
        """ Sets up actions with a given prefix, using the Application as the ActionMap.

        Args:
            actions (`dict`): Maps the action names to dictionaries containing their parameters.
            action_map (:class:`~Gio.ActionMap`): The object implementing the action map interface to register actions
        """
        if action_map is None:
            action_map = Gio.Application.get_default()

        for action_name, details in actions.items():
            state = details.get('state')
            param = details.get('parameter_type')
            enabled = details.get('enabled')

            if param is not None:
                param = GLib.VariantType.new(Builder._glib_type_strings[param])

            if state is not None:
                state = GLib.Variant(Builder._glib_type_strings[type(state)], state)
                action = Gio.SimpleAction.new_stateful(action_name, param, state)
            else:
                action = Gio.SimpleAction.new(action_name, param)

            for event in ['activate', 'change-state']:
                handler = details.get(event.replace('-', '_'))
                if handler is not None:
                    action.connect(event, handler)

            action_map.add_action(action)

            if enabled is not None:
                action.set_enabled(enabled)

        return action_map
