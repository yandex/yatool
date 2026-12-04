cdef extern from "devtools/executor/proc_util/proc_util.h" namespace "NProcUtil" nogil:
    cdef cppclass TSubreaperApplicant:
        TSubreaperApplicant() except +
        void Close() except +

cdef class SubreaperApplicant:
    cdef TSubreaperApplicant obj

    def close(self):
        self.obj.Close()
