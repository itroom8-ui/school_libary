from aiogram.fsm.state import State, StatesGroup


class ProfileForm(StatesGroup):
    full_name = State()
    age = State()
    class_name = State()


class RequestForm(StatesGroup):
    full_name = State()
    age = State()
    class_name = State()
    days = State()
    confirmation = State()


class SearchForm(StatesGroup):
    query = State()


class AddBookForm(StatesGroup):
    photo = State()
    title = State()
    author = State()
    category = State()
    description = State()
    copies = State()


class EditBookForm(StatesGroup):
    value = State()


class ReadingCollectionForm(StatesGroup):
    title = State()
    description = State()
    books = State()


class ReviewForm(StatesGroup):
    comment = State()


class BookSuggestionForm(StatesGroup):
    title = State()
    author = State()
    reason = State()


class ClassOverviewForm(StatesGroup):
    class_name = State()


class BookReservationForm(StatesGroup):
    class_name = State()
    copies = State()
    start_date = State()
    end_date = State()