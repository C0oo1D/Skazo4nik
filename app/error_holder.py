from sys import version_info
from enum import IntFlag, auto
from typing import Annotated, Iterator, Self
from operator import or_
from functools import reduce, partial


class InPlaceFlag(IntFlag):
    """IntFlag with additional in-place operations as syntax sugar"""

    @classmethod
    def init(cls, state_holder: 'ErrorBase'):
        if hasattr(cls, '_set'):
            raise ValueError(f'Enum factory {cls.__name__!r} is inited already')
        if hasattr(state_holder.__enum__, '_set'):
            raise ValueError(f'Enum factory in provided {state_holder=!r} is inited already')

        # Direct properties
        cls.is_set = property(state_holder.is_set)
        cls.is_unset = property(state_holder.is_unset)
        cls.is_match = property(state_holder.is_match)
        cls.exclude = property(state_holder.exclude)
        cls.msg = property(state_holder.msg_from)
        cls.msgs = property(state_holder.msgs_from)
        cls.metadata = property(state_holder.metadata_from)

        # Hidden usage in methods (didn't find appropriate alternative as property func)
        cls._set = state_holder.set
        cls._unset = state_holder.unset
        cls._reset = state_holder.reset
        cls._toggle = state_holder.toggle

    def set(self):
        return self._set(self)

    def unset(self):
        return self._unset(self)

    def reset(self):
        return self._reset(self)

    def toggle(self):
        return self._toggle(self)


class ErrorBase[T: InPlaceFlag]:
    """Error state holder with annotated descriptions (used as enum.IntFlag)"""
    __enum__: T  # IntFlag enum factory
    __state__: T  # IntFlag enum state holder
    NO_ERROR: T  # IntFlag default state, that equal to 0 (when no error is set)
    _combine = partial(reduce, or_)  # helper to make combined single flag from multiple flags

    def __new__(cls, *args, **kwargs):
        """Init InPlaceFlag (enum.IntFlag subclass) at first error holder instance init"""
        # Base checks
        if cls == ErrorBase:
            raise ValueError('Cannot init base class directly: there is no any error')
        if 'annotations' in globals() and (version := version_info[:2]) < (3, 14):
            raise ValueError(f"Cannot use 'from __future__ import annotations' at {cls.__name__!r}"
                             f" init level before python 3.14 (typing.Annotated is stored as str),"
                             f" current python version: {'.'.join(map(str, version))}")
        if hasattr(cls, '__enum__'):
            raise ValueError(f'{cls.__name__!r} reinit is prohibited, do it really needed?'
                             ' (multiple holders for single type errors seems wrong)')

        # Checks for explicit enum factory init (error str in typing.Annotated, no values provided)
        if fields := cls.__annotations__.keys():
            if not_annotated := [k for k in cls.__dict__ - fields if not k.startswith('_')]:
                raise ValueError(f'{cls.__name__!r} not annotated items found: {not_annotated}')  # noqa pycharm linter bug
            if values_set := [attr for attr in fields if hasattr(cls, attr)]:
                raise ValueError(f"{cls.__name__!r} using enum.auto() for items,"
                                 f" but user provided it's own values: {values_set}")

        # Prepare for implicit enum factory init (error str in values, no annotations provided)
        else:
            fields = {}
            for k, v in cls.__dict__.items():
                if not k.startswith('_'):
                    if isinstance(v, str):
                        fields[k] = Annotated[T, v]
                    elif isinstance(v, tuple) and v and isinstance(v[0], str):
                        fields[k] = Annotated[T, *v]
                    else:
                        raise ValueError(f'{cls.__name__!r} wrong item provided: {v} ({type(v)}),'
                                         f' expected str or tuple[str, Any, ...]')
            cls.__annotations__, fields = fields, fields.keys()

        # Init holder structure
        cls.__enum__ = InPlaceFlag(cls.__name__, {'NO_ERROR': 0} | {k: auto() for k in fields})
        cls.__state__ = cls.NO_ERROR = cls.__enum__.NO_ERROR
        [setattr(cls, x.name, x) for x in cls.__enum__]
        cls.__enum__.init(state_holder := super().__new__(cls, *args, **kwargs))
        return state_holder

    def __bool__(self):
        return bool(self.__state__)

    def __int__(self):
        return int(self.__state__)

    def __str__(self):
        return str(self.__state__)

    def __repr__(self):
        return repr(self.__state__)

    def __or__(self, error_s: T) -> Self:
        """Set error(s)
        Example: error |= error.SOME_ERROR -> error.SOME_ERROR in error == True"""
        self.__state__ |= error_s
        return self

    def __and__(self, error_s: T) -> Self:
        """Unset ~inverted error(s) or reset current state to default (not inverted NO_ERROR)
        Example unset: error &= ~error.SOME_ERROR -> error.SOME_ERROR in error == False
        Example reset to default: error &= error.NO_ERROR -> error == error.NO_ERROR"""
        self.__state__ &= error_s
        return self

    def __xor__(self, error_s: T) -> Self:
        """Toggle error(s)
        Example: error ^= error.SOME_ERROR -> error.SOME_ERROR in error == True
                 error ^= error.SOME_ERROR -> error.SOME_ERROR in error == False"""
        self.__state__ ^= error_s
        return self

    def is_set(self, first_error: T, *errors: T) -> bool:
        """Checks that all provided errors are set"""
        provided = self._combine(first_error, *errors) if errors else first_error
        return self.__state__ & provided == provided

    def is_unset(self, first_error: T, *errors: T) -> bool:
        """Checks that all provided errors are unset"""
        provided = self._combine(first_error, *errors) if errors else first_error
        return self.__state__ & provided == self.NO_ERROR

    def is_match(self, first_error: T, *errors: T) -> bool:
        """Checks that all provided errors match the current state"""
        provided = self._combine(first_error, *errors) if errors else first_error
        return self.__state__ == provided

    def set(self, first_error: T, *errors: T) -> Self:
        """Set error(s)"""
        return self.__or__(self._combine(first_error, *errors) if errors else first_error)

    def unset(self, first_error: T, *errors: T) -> Self:
        """Unset error(s)"""
        return self.__and__(~self._combine(first_error, *errors) if errors else ~first_error)

    def toggle(self, first_error: T, *errors: T) -> Self:
        """Toggle error(s)"""
        return self.__xor__(self._combine(first_error, *errors) if errors else first_error)

    def reset(self, *errors: T) -> Self:
        """Reset internal state to error(s), if provided, or to NO_ERROR by default"""
        self.__state__ = (self.NO_ERROR if not errors
                          else errors[0] if len(errors) == 1
                          else self._combine(*errors))
        return self

    def exclude(self, first_error: T, *errors: T) -> T:
        """Return unbound flag(s) excluding provided, used to compare without changes"""
        return self.__state__ & ~self._combine(first_error, *errors)

    def _metadata_it(self, state: T) -> Iterator[str]:
        fields = self.__annotations__
        return (fields[k].__metadata__ for k in state._name_.split('|'))

    def msg_from(self, state: T) -> str:
        """Get error message with the highest priority set in provided state
        NOTE: lowest int-valued error (order at class nesting is matter) or empty str"""
        return next(self._metadata_it(state))[0] if state else ''

    def msgs_from(self, state: T) -> tuple[str, ...]:
        """Get all error messages that were set in provided state"""
        return tuple(x[0] for x in self._metadata_it(state)) if state else ()

    def metadata_from(self, state: T) -> tuple[str, ...]:
        """Get error metadata with the highest priority set in provided state
        NOTE: lowest int-valued error (order at class nesting is matter) or empty tuple"""
        return tuple(next(self._metadata_it(state))[1:]) if state else ()

    @property
    def msg(self) -> str:
        """Get error message with the highest priority set in current state
        NOTE: lowest int-valued error (order at class nesting is matter) or empty str"""
        return self.msg_from(self.__state__)

    @property
    def msgs(self) -> tuple[str, ...]:
        """Get all error messages that were set in current state"""
        return self.msgs_from(self.__state__)

    @property
    def metadata(self) -> tuple:
        """Get error metadata with the highest priority set in current state
        NOTE: lowest int-valued error (order at class nesting is matter) or empty tuple"""
        return self.metadata_from(self.__state__)


if __name__ == '__main__':
    from enum import Enum
    from typing import NamedTuple


    class MyErrorExplicit[T: InPlaceFlag](ErrorBase):
        ERROR_1: Annotated[T, 'E1 msg']
        ERROR_2: Annotated[T, 'E2 msg', []]  # list as metadata


    class MyErrorImplicit(ErrorBase):
        ERROR_1 = 'E1 msg'
        ERROR_2 = 'E2 msg', []  # list as metadata


    class Ways(Enum):
        Classic = '{type_i}.1.{group_i}.{i}: {test}'
        Method = '{type_i}.2.{group_i}.{i}: {test}'
        InPlace = '{type_i}.3.{group_i}.{i}: {test}'


    def run_tests(*handlers):
        """Test 3 ways to handle errors:
            1. Classic way (as IntFlag, but with result storage)
            2. Method way (with additional possibilities)
            3. In-place way (the same as Method way, but used through InPlaceFlag properties)"""
        for type_i, my_error in enumerate(handlers, 1):
            print(f'\n{type_i}. Started {(name := type(my_error).__name__)} tests:')

            State = NamedTuple('State', [('bool', bool), ('int', int), ('str', str), ('repr', str),
                                         ('msg', str), ('msgs', tuple), ('metadata', tuple),
                                         ('is_set', bool), ('is_unset', bool), ('is_match', bool)])
            default = State(False, 0, '0', f'<{name}.NO_ERROR: 0>', '', (), (), False, True, False)
            state_1 = State(True, 1, '1', f'<{name}.ERROR_1: 1>', 'E1 msg', ('E1 msg',), (),
                            False, False, False)
            state_2 = State(True, 2, '2', f'<{name}.ERROR_2: 2>', 'E2 msg', ('E2 msg',), ([],),
                            False, False, False)
            state_3 = State(True, 3, '3', f'<{name}.ERROR_1|ERROR_2: 3>', 'E1 msg',
                            ('E1 msg', 'E2 msg'), (), True, False, True)

            test_state = my_error.ERROR_1 | my_error.ERROR_2


            def check(current: type[my_error], expected: State, test_name: str):
                print(f'\t\t\t{test_name}... ', end='')
                assert (state := bool(current)) == expected.bool, f'Failed at bool: {state=!r}, but {expected.bool=!r}'
                assert (state := int(current)) == expected.int, f'Failed at int: {state=!r}, but {expected.int=!r}'
                assert (state := str(current)) == expected.str, f'Failed at str: {state=!r}, but {expected.str=!r}'
                assert (state := repr(current)) == expected.repr, f'Failed at repr: {state=!r}, but {expected.repr=!r}'
                assert (state := current.msg) == expected.msg, f'Failed at msg: {state=!r}, but {expected.msg=!r}'
                assert (state := current.msgs) == expected.msgs, f'Failed at msgs: {state=!r}, but {expected.msgs=!r}'
                assert (state := current.metadata) == expected.metadata, f'Failed at metadata: {state=!r}, but {expected.metadata=!r}'
                assert (state := current.is_set(test_state)) == expected.is_set, f'Failed at is_set: {state=!r}, but {expected.is_set=!r}'
                assert (state := current.is_unset(test_state)) == expected.is_unset, f'Failed at is_unset: {state=!r}, but {expected.is_unset=!r}'
                assert (state := current.is_match(test_state)) == expected.is_match, f'Failed at is_match: {state=!r}, but {expected.is_match=!r}'
                print('OK')

            for way_i, way in enumerate(Ways, 1):
                print(f'\t{type_i}.{way_i}. {way.name} way:')

                # type.way.1 Common functionality
                print(f'\t\t{type_i}.{way_i}.1. Common functionality group:')
                way_sub = partial(way.value.format, type_i=type_i, group_i=1)

                ## type.way.1.0 Starting check
                check(my_error, default, way_sub(i=0, test='Starting check'))

                ## type.way.1.1 Set one first (one result)
                match way:
                    case Ways.Classic:
                        my_error |= my_error.ERROR_2
                    case Ways.Method:
                        my_error.set(my_error.ERROR_2)
                    case Ways.InPlace:
                        my_error.ERROR_2.set()
                check(my_error, state_2, way_sub(i=1, test='Set one first (one result)'))

                ## type.way.1.2. Set one second (combined result)
                match way:
                    case Ways.Classic:
                        my_error |= my_error.ERROR_1
                    case Ways.Method:
                        my_error.set(my_error.ERROR_1)
                    case Ways.InPlace:
                        my_error.ERROR_1.set()
                check(my_error, state_3, way_sub(i=2, test='Set one second (combined result)'))

                ## type.way.1.3. Reset to default (explicit)
                match way:
                    case Ways.Classic:
                        my_error &= my_error.NO_ERROR
                    case Ways.Method:
                        my_error.reset(my_error.NO_ERROR)
                    case Ways.InPlace:
                        my_error.NO_ERROR.reset()
                check(my_error, default, way_sub(i=3, test='Reset to default (explicit)'))

                ## type.way.1.4. Set combined
                match way:
                    case Ways.Classic:
                        my_error |= my_error.ERROR_2 | my_error.ERROR_1
                    case Ways.Method:
                        my_error.set(my_error.ERROR_2 | my_error.ERROR_1)
                    case Ways.InPlace:
                        (my_error.ERROR_2 | my_error.ERROR_1).set()
                check(my_error, state_3, way_sub(i=4, test='Set combined'))

                ## type.way.1.5. Unset one first (one result)
                match way:
                    case Ways.Classic:
                        my_error &= ~my_error.ERROR_2
                    case Ways.Method:
                        my_error.unset(my_error.ERROR_2)
                    case Ways.InPlace:
                        my_error.ERROR_2.unset()
                check(my_error, state_1, way_sub(i=5, test='Unset one first (one result)'))

                ## type.way.1.6. Unset one second (default result)
                match way:
                    case Ways.Classic:
                        my_error &= ~my_error.ERROR_1
                    case Ways.Method:
                        my_error.unset(my_error.ERROR_1)
                    case Ways.InPlace:
                        my_error.ERROR_1.unset()
                check(my_error, default, way_sub(i=6, test='Unset one second (default result)'))

                ## type.way.1.7. Toggle one first (one result)
                match way:
                    case Ways.Classic:
                        my_error ^= my_error.ERROR_1
                    case Ways.Method:
                        my_error.toggle(my_error.ERROR_1)
                    case Ways.InPlace:
                        my_error.ERROR_1.toggle()
                check(my_error, state_1, way_sub(i=7, test='Toggle one first (one result)'))

                ## type.way.1.8. Toggle combined (one result)
                match way:
                    case Ways.Classic:
                        my_error ^= my_error.ERROR_1 | my_error.ERROR_2
                    case Ways.Method:
                        my_error.toggle(my_error.ERROR_1 | my_error.ERROR_2)
                    case Ways.InPlace:
                        (my_error.ERROR_1 | my_error.ERROR_2).toggle()
                check(my_error, state_2, way_sub(i=8, test='Toggle combined (one result)'))

                ## type.way.1.9. Toggle one second (default result)
                match way:
                    case Ways.Classic:
                        my_error ^= my_error.ERROR_2
                    case Ways.Method:
                        my_error.toggle(my_error.ERROR_2)
                    case Ways.InPlace:
                        my_error.ERROR_2.toggle()
                check(my_error, default, way_sub(i=9, test='Toggle one second (default result)'))



                # type.way.2 Additional functionality
                if way is Ways.Classic:
                    continue
                print(f'\t\t{type_i}.{way_i}.2. Additional functionality group:')
                way_sub = partial(way.value.format, type_i=type_i, group_i=2)

                ## type.way.2.1. Reset to one first (one result)
                match way:
                    case Ways.Method:
                        my_error.reset(my_error.ERROR_1)
                    case Ways.InPlace:
                        my_error.ERROR_1.reset()
                check(my_error, state_1, way_sub(i=1, test='Reset to one first (one result)'))

                ## type.way.2.2. Reset to one second (one result)
                match way:
                    case Ways.Method:
                        my_error.reset(my_error.ERROR_2)
                    case Ways.InPlace:
                        my_error.ERROR_2.reset()
                check(my_error, state_2, way_sub(i=2, test='Reset to one second (one result)'))

                ## type.way.2.3. Reset to combined
                match way:
                    case Ways.Method:
                        my_error.reset(my_error.ERROR_2 | my_error.ERROR_1)
                    case Ways.InPlace:
                        (my_error.ERROR_2 | my_error.ERROR_1).reset()
                check(my_error, state_3, way_sub(i=3, test='Reset to combined'))

                ## type.way.2.4. Exclude one (result unchanged)
                match way:
                    case Ways.Method:
                        assert my_error.exclude(my_error.ERROR_2) == my_error.ERROR_1
                    case Ways.InPlace:
                        assert my_error.ERROR_2.exclude == my_error.ERROR_1
                check(my_error, state_3, way_sub(i=4, test='Exclude one (result unchanged)'))

                ## type.way.2.5. Exclude second (result unchanged)
                match way:
                    case Ways.Method:
                        assert my_error.exclude(my_error.ERROR_1) == my_error.ERROR_2
                    case Ways.InPlace:
                        assert my_error.ERROR_1.exclude == my_error.ERROR_2
                check(my_error, state_3, way_sub(i=5, test='Exclude second (result unchanged)'))

                ## type.way.2.6. Exclude combined (result unchanged)
                match way:
                    case Ways.Method:
                        assert my_error.exclude(my_error.ERROR_2 | my_error.ERROR_1) == my_error.NO_ERROR
                    case Ways.InPlace:
                        assert (my_error.ERROR_2 | my_error.ERROR_1).exclude == my_error.NO_ERROR
                check(my_error, state_3, way_sub(i=6, test='Exclude combined (result unchanged)'))



                # type.way.3 Method-only functionality
                if way is Ways.InPlace:
                    continue
                print(f'\t\t{type_i}.{way_i}.3. Method-only functionality group:')
                way_sub = partial(way.value.format, type_i=type_i, group_i=3)

                ## type.way.3.1. Set multiple
                my_error.set(my_error.ERROR_2, my_error.ERROR_1)
                check(my_error, state_3, way_sub(i=1, test='Set multiple'))

                ## type.way.3.2. Reset to one default (implicit: my_error.NO_ERROR)
                my_error.reset()
                check(my_error, default, way_sub(i=2, test='Reset to one default (implicit: my_error.NO_ERROR)'))

                ## type.way.3.3. Reset to multiple
                my_error.reset(my_error.ERROR_2, my_error.ERROR_1)
                check(my_error, state_3, way_sub(i=3, test='Reset to multiple'))
                my_error.reset()  # reset to default for next iterations

            print(f'Finished {name} tests successfully')


    run_tests(MyErrorExplicit(), MyErrorImplicit())
