#ifndef PYSAR_CORE_MODULE_BUFFER_H
#define PYSAR_CORE_MODULE_BUFFER_H

#include <Python.h>

static inline PyObject *snapshot_buffer(const Py_buffer *buffer)
{
    // Only a full bytes object is safe to borrow while the GIL is released. Other exporters are copied.
    PyObject *owner = buffer->obj;
    if (owner != NULL && PyBytes_Check(owner) && PyBytes_Size(owner) == buffer->len &&
        PyBytes_AsString(owner) == buffer->buf) {
        return Py_NewRef(owner);
    }

    return PyBytes_FromStringAndSize(buffer->buf, buffer->len);
}

#endif
